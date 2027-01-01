"""The job that posts the comment about a used-up quota.

Its only argument is our id of the run: the queue library logs job arguments.
Nothing is decided here (see ``QuotaNotice``), and no exception is let out: the
queue library would log its text.

A lost job is a comment less, and nothing repeats it.
"""

from typing import Any

import structlog

from app.services.quota_notice import QuotaNotice

log = structlog.get_logger(__name__)

# Key of the service in the worker's context (see worker.py). The value is
# None if the GitHub App is not configured; then nobody can comment.
QUOTA_NOTICE = "quota_notice"

_MAX_ID = 2**63 - 1


async def post_quota_notice(ctx: dict[str, Any], run_id: Any = None) -> str:
    """Post the comment about one blocked run. Returns the outcome."""
    # `type(...) is int`: True must not pass as run 1.
    if type(run_id) is not int or not 0 < run_id <= _MAX_ID:
        # Not queued by our code.
        log.error("quota_notice_job_arguments_invalid")
        return "invalid"
    service: QuotaNotice | None = ctx[QUOTA_NOTICE]
    if service is None:
        return "not_configured"
    problem: str | None = None
    try:
        return (await service.post(run_id)).value
    except Exception as exc:
        problem = type(exc).__name__
    log.error("quota_notice_job_error", review_run_id=run_id, error_type=problem)
    return "error"
