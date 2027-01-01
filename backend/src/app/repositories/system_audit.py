"""The rows of ``audit_log`` about what CodeSage did by itself.

For the few things in ``_BY_ITSELF``: nobody asked for them, and they end what an
administrator decided. The actor is ``NOBODY``: ids begin at 1, here and at GitHub. So
no such row can be taken for one of a person, and none of a person can be written here.
"""

from datetime import datetime

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditLog
from app.repositories.audit_log import REPOSITORY_TARGET
from app.repositories.context import SystemContext

NOBODY = 0
BECAME_PUBLIC_ACTION = "system.repository.became_public"
_BY_ITSELF = frozenset({BECAME_PUBLIC_ACTION})


def _require(ctx: SystemContext) -> None:
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")


async def add_system_entry(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    action: str,
    repository_id: int,
    reference: str,
    now: datetime,
    old_value: str,
    new_value: str,
) -> int:
    """Returns the row's id. In the caller's transaction, next to what it records.

    ``reference``: a delivery id, or the name of a run. There was no request, so the
    route says which part of CodeSage it was.
    """
    _require(ctx)
    if action not in _BY_ITSELF:
        raise ValueError("not something that CodeSage does by itself")
    result = await session.execute(
        insert(AuditLog)
        .values(
            occurred_at=now,
            actor_user_id=NOBODY,
            actor_github_user_id=NOBODY,
            action=action,
            method="SYSTEM",
            route=ctx.reason,
            target_type=REPOSITORY_TARGET,
            target_id=repository_id,
            request_id=reference,
            old_value=old_value,
            new_value=new_value,
        )
        .returning(AuditLog.id)
    )
    return int(result.scalar_one())
