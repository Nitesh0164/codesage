"""The hourly deletion of code that was kept long enough.

Nothing is decided here (see ``RetentionService``), and no exception is let out: the
queue library would log its text.
"""

from typing import Any

import structlog

from app.services.retention import RetentionService

log = structlog.get_logger(__name__)

# Key in the worker's context (see worker.py).
RETENTION_SERVICE = "retention_service"


async def purge_stored_code(ctx: dict[str, Any]) -> str:
    service: RetentionService = ctx[RETENTION_SERVICE]
    problem: str | None = None
    try:
        purged = await service.purge()
    except Exception as exc:
        # The database is unreachable, most likely. Next hour again.
        problem = type(exc).__name__
    if problem is not None:
        log.error("code_purge_error", error_type=problem)
        return "error"
    if purged:
        log.info("stored_code_purged", findings=purged)
    return f"purged={purged}"
