"""The hourly deletion of what was kept long enough.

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
    # Also if the first one failed: they have nothing to do with each other.
    await _delete_skipped_runs(service)
    if problem is not None:
        log.error("code_purge_error", error_type=problem)
        return "error"
    if purged:
        log.info("stored_code_purged", findings=purged)
    return f"purged={purged}"


async def _delete_skipped_runs(service: RetentionService) -> None:
    try:
        deleted = await service.delete_skipped()
    except Exception as exc:
        problem = type(exc).__name__
    else:
        if deleted:
            log.info("skipped_runs_deleted", runs=deleted)
        return
    log.error("skipped_runs_error", error_type=problem)
