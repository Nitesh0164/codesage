"""The jobs that run generated tests in the sandbox.

``run_generated_tests(run_id)`` executes the tests of one run. Its only argument is our
id: the queue library logs job arguments, and no secret and no code belongs into Redis.
``recover_sandbox()`` runs when the worker starts and then every minute. It clears away
what a crash left behind and queues the next run that waits.

What waits is in PostgreSQL, so nobody has to call this worker after a review. Nothing
is decided here (``app.services.sandbox_runs``), and no exception is let out: the queue
library would log its text.
"""

from typing import Any

import structlog

from app.jobs.queue import JobQueue
from app.services.sandbox_runs import BUSY, NO_DOCKER, SandboxRuns

log = structlog.get_logger(__name__)

# Key in the worker's context (see sandbox_worker.py). None if the GitHub App is not
# configured: then no file can be read.
SANDBOX_RUNS = "sandbox_runs"

_MAX_ID = 2**63 - 1


async def run_generated_tests(ctx: dict[str, Any], run_id: Any = None) -> str:
    # `type(...) is int`: True must not pass as run 1.
    if type(run_id) is not int or not 0 < run_id <= _MAX_ID:
        # Not queued by our code.
        log.error("sandbox_job_arguments_invalid")
        return "invalid"
    runs: SandboxRuns | None = ctx[SANDBOX_RUNS]
    if runs is None:
        return "not_configured"
    problem: str | None = None
    outcome = "error"
    try:
        outcome = await runs.execute(run_id)
    except Exception as exc:
        problem = type(exc).__name__
    if problem is not None:
        log.error("sandbox_job_error", review_run_id=run_id, error_type=problem)
    elif outcome not in (BUSY, NO_DOCKER):
        # There is room again. Otherwise the next one would wait for the sweep.
        await _queue_next(ctx, runs)
    return outcome


async def recover_sandbox(ctx: dict[str, Any]) -> str:
    runs: SandboxRuns | None = ctx[SANDBOX_RUNS]
    if runs is None:
        return "not_configured"
    problem: str | None = None
    try:
        if not await runs.tidy():
            # It is in the log. What waits stays where it is.
            return NO_DOCKER
    except Exception as exc:
        problem = type(exc).__name__
    if problem is not None:
        log.error("sandbox_recovery_error", error_type=problem)
        return "error"
    return f"queued={await _queue_next(ctx, runs)}"


async def _queue_next(ctx: dict[str, Any], runs: SandboxRuns) -> int:
    problem: str | None = None
    try:
        run_id = await runs.next_waiting()
        if run_id is None:
            return 0
        return int(await JobQueue(ctx["redis"]).enqueue_sandbox_run(run_id))
    except Exception as exc:
        problem = type(exc).__name__
    log.warning("sandbox_queue_error", error_type=problem)
    return 0
