"""The worker's hourly clean-up of login sessions.

A session that was signed out or has expired is refused at once; that does
not depend on this job. The job only deletes the rows of sessions that
ended more than a week ago, so the table does not grow for ever.

It hands the work to ``SessionService`` and lets no exception out: the
queue library would log its text.
"""

from typing import Any

import structlog

from app.services.sessions import SessionService

log = structlog.get_logger(__name__)

# Key of the service in the worker's context (see worker.py).
SESSIONS = "session_service"


async def purge_ended_sessions(ctx: dict[str, Any]) -> str:
    service: SessionService = ctx[SESSIONS]
    problem: str | None = None
    try:
        deleted = await service.purge()
    except Exception as exc:
        # The database is unreachable, most likely. Next hour again.
        problem = type(exc).__name__
    if problem is not None:
        log.error("session_purge_error", error_type=problem)
        return "error"
    if deleted:
        log.info("ended_sessions_purged", deleted=deleted)
    return f"deleted={deleted}"
