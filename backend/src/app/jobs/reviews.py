"""The jobs that work through review runs.

``process_review_run(run_id)`` takes one run to its end. Its only argument is our id:
the queue library logs job arguments. ``recover_reviews()`` runs when the
worker starts and then every minute; it queues what waits and ends what nobody
will finish.

What has to be done is in PostgreSQL, so a lost job is a delay of a minute.
Nothing is decided here (``app.services.run_processing``), and no exception is let
out: the queue library would log its text.
"""

from typing import Any

import structlog

from app.jobs.queue import JobQueue
from app.services.run_processing import BUSY, RunProcessor, RunSweep

log = structlog.get_logger(__name__)

# Keys in the worker's context (see review_worker.py). The processor is None if the
# GitHub App is not configured; then nothing can be read.
RUN_PROCESSOR = "run_processor"
RUN_SWEEP = "run_sweep"

_MAX_ID = 2**63 - 1


async def process_review_run(ctx: dict[str, Any], run_id: Any = None) -> str:
    # `type(...) is int`: True must not pass as run 1.
    if type(run_id) is not int or not 0 < run_id <= _MAX_ID:
        # Not queued by our code.
        log.error("review_job_arguments_invalid")
        return "invalid"
    processor: RunProcessor | None = ctx[RUN_PROCESSOR]
    if processor is None:
        return "not_configured"
    problem: str | None = None
    outcome = "error"
    try:
        outcome = await processor.process(run_id)
    except Exception as exc:
        problem = type(exc).__name__
    if problem is not None:
        log.error("review_job_error", review_run_id=run_id, error_type=problem)
    if outcome != BUSY:
        # There is room again. Otherwise the next one would wait for the sweep.
        await _queue_waiting(ctx)
    return outcome


async def recover_reviews(ctx: dict[str, Any]) -> str:
    sweep: RunSweep = ctx[RUN_SWEEP]
    problem: str | None = None
    try:
        waiting = await sweep.sweep()
        queued = await _enqueue(ctx, waiting)
        return f"waiting={len(waiting)} queued={queued}"
    except Exception as exc:
        problem = type(exc).__name__
    log.error("review_recovery_error", error_type=problem)
    return "error"


async def _queue_waiting(ctx: dict[str, Any]) -> None:
    sweep: RunSweep = ctx[RUN_SWEEP]
    problem: str | None = None
    try:
        await _enqueue(ctx, await sweep.waiting())
    except Exception as exc:
        problem = type(exc).__name__
    if problem is not None:
        log.warning("review_queue_error", error_type=problem)


async def _enqueue(ctx: dict[str, Any], run_ids: list[int]) -> int:
    if ctx[RUN_PROCESSOR] is None:
        return 0
    queue = JobQueue(ctx["redis"])
    return sum([await queue.enqueue_review_run(run_id) for run_id in run_ids])
