"""GitHub said whether a repository is public. What follows from that, in one place for
both who hear of it: the webhook, and whoever asks GitHub before tests are run.

Everything happens in the caller's transaction.
"""

from datetime import datetime

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.context import SystemContext
from app.repositories.installations import EventClock, set_visibility
from app.repositories.system_audit import BECAME_PUBLIC_ACTION, add_system_entry

log = structlog.get_logger(__name__)


async def record_public(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    github_installation_id: int,
    github_repository_id: int,
    clock: EventClock,
    reference: str,
    now: datetime,
) -> bool:
    """It is public: the sandbox approval ends. False: nothing was left to change.

    The record in ``audit_log`` is for whoever gave the approval, or has just seen
    "private" in the administration.
    """
    before = await set_visibility(
        session,
        ctx,
        github_installation_id=github_installation_id,
        github_repository_id=github_repository_id,
        private=False,
        clock=clock,
    )
    if before is None:
        return False
    if before.was_private or before.was_approved:
        await add_system_entry(
            session,
            ctx,
            action=BECAME_PUBLIC_ACTION,
            repository_id=before.repository_id,
            reference=reference,
            now=now,
            # Of the approval.
            old_value="on" if before.was_approved else "off",
            new_value="off",
        )
        log.warning(
            "repository_became_public",
            repository_id=before.repository_id,
            approval_ended=before.was_approved,
        )
    return True


async def record_private(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    github_installation_id: int,
    github_repository_id: int,
    clock: EventClock,
) -> bool:
    """It is private. That gives no approval back. False: old news."""
    before = await set_visibility(
        session,
        ctx,
        github_installation_id=github_installation_id,
        github_repository_id=github_repository_id,
        private=True,
        clock=clock,
    )
    return before is not None
