"""The two access-sync jobs of the worker.

``sync_user_access(user_id)`` runs one sync of one user. Its only argument
is our numeric user id: the queue library logs job arguments, and an id
says nothing about a person.

``dispatch_access_syncs()`` runs once a minute (see ``worker.py``) and
queues a job for every user who is due.

Both hand the work to ``AccessSyncService``; nothing is decided here.
Neither lets an exception out: the queue library would log its text.
"""

from typing import Any

import structlog

from app.jobs.queue import JobQueue
from app.services.access_sync import AccessSyncService

log = structlog.get_logger(__name__)

# Key of the service in the worker's context (see worker.py). The value is
# None if sign-in is not configured; then there is nobody to sync.
ACCESS_SYNC = "access_sync_service"

_MAX_ID = 2**63 - 1


async def sync_user_access(ctx: dict[str, Any], user_id: Any = None) -> str:
    """Sync one user if they are (still) due. Returns the outcome (for the log)."""
    # `bool` is an `int` in Python; True must not pass as user 1.
    if (
        not isinstance(user_id, int)
        or isinstance(user_id, bool)
        or not 0 < user_id <= _MAX_ID
    ):
        # Not queued by our code.
        log.error("access_sync_job_arguments_invalid")
        return "invalid"
    service: AccessSyncService | None = ctx[ACCESS_SYNC]
    if service is None:
        return "not_configured"
    problem: str | None = None
    try:
        return (await service.sync_if_due(user_id)).value
    except Exception as exc:
        # The database is unreachable, most likely. Nothing was stored;
        # the user stays due and the dispatcher queues them again.
        problem = type(exc).__name__
    log.error("access_sync_job_error", user_id=user_id, error_type=problem)
    return "error"


async def dispatch_access_syncs(ctx: dict[str, Any]) -> str:
    """Queue every user who is due; remove access rows that are too old."""
    service: AccessSyncService | None = ctx[ACCESS_SYNC]
    if service is None:
        return "not_configured"
    # The worker's own Redis connection, set up with our JSON serialiser.
    queue = JobQueue(ctx["redis"])
    problem: str | None = None
    try:
        report = await service.dispatch(queue.enqueue_access_sync)
        return (
            f"due={report.due} queued={report.queued} "
            f"expired_rows={report.expired_rows}"
        )
    except Exception as exc:
        problem = type(exc).__name__
    log.error("access_dispatch_error", error_type=problem)
    return "error"
