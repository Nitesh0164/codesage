"""The two webhook jobs of the worker.

``process_github_webhook(delivery_id)`` runs one attempt for one delivery.
Its only argument is the delivery id: the queue library logs job arguments,
and everything else about a delivery lives in PostgreSQL.

``recover_webhook_deliveries()`` is the sweep the worker runs when it starts
and then every minute (see ``worker.py``).

Both hand the work to ``WebhookProcessor``; nothing is decided here. Neither
lets an exception out: the queue library would log its text.
"""

from typing import Any

import structlog

from app.github.webhook_events import valid_delivery_id
from app.jobs.queue import JobQueue
from app.models import ReviewRunStatus
from app.services.run_follow_up import RunFollowUp
from app.services.webhook_processing import ProcessOutcome, WebhookProcessor

log = structlog.get_logger(__name__)

# Key of the processor in the worker's context (see worker.py).
PROCESSOR = "webhook_processor"
RUN_FOLLOW_UP = "run_follow_up"


async def process_github_webhook(ctx: dict[str, Any], delivery_id: Any = None) -> str:
    """Run one attempt for one delivery. Returns the outcome (for the log)."""
    if not isinstance(delivery_id, str) or valid_delivery_id(delivery_id) is None:
        # Not queued by our code (it only queues ids the API accepted).
        log.error("webhook_job_arguments_invalid")
        return "invalid"
    processor: WebhookProcessor = ctx[PROCESSOR]
    problem: str | None = None
    try:
        outcome = await processor.process(delivery_id)
        if outcome is ProcessOutcome.PROCESSED:
            await _follow_up(ctx, delivery_id)
        return outcome.value
    except Exception as exc:
        # The database is unreachable, most likely. The delivery stays
        # queued in PostgreSQL and the sweep picks it up again.
        problem = type(exc).__name__
    log.error("webhook_job_error", delivery_id=delivery_id, error_type=problem)
    return "error"


async def _follow_up(ctx: dict[str, Any], delivery_id: str) -> None:
    """Queue what the run of this delivery needs. The delivery is done and stays
    done, whatever happens here."""
    follow_up: RunFollowUp = ctx[RUN_FOLLOW_UP]
    problem: str | None = None
    try:
        run = await follow_up.run_of(delivery_id)
        queue = JobQueue(ctx["redis"])
        if run is not None and run.status is ReviewRunStatus.QUEUED:
            await queue.enqueue_review_run(run.run_id)
        if run is not None and run.status is ReviewRunStatus.QUOTA_BLOCKED:
            await queue.enqueue_quota_notice(run.run_id)
    except Exception as exc:
        problem = type(exc).__name__
    if problem is not None:
        log.warning(
            "webhook_follow_up_failed", delivery_id=delivery_id, error_type=problem
        )


async def recover_webhook_deliveries(ctx: dict[str, Any]) -> str:
    """Give up overdue deliveries, delete old rows, queue what is due."""
    processor: WebhookProcessor = ctx[PROCESSOR]
    # The worker's own Redis connection, set up with our JSON serialiser.
    queue = JobQueue(ctx["redis"])
    problem: str | None = None
    try:
        report = await processor.recover(queue.enqueue_webhook)
        return f"given_up={report.given_up} due={report.due} queued={report.queued}"
    except Exception as exc:
        problem = type(exc).__name__
    log.error("webhook_recovery_error", error_type=problem)
    return "error"
