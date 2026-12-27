"""Queries for the ``audit_log`` table: add a row, read rows. Nothing else.

There is no function that changes or deletes a row, and the database
refuses both as well (trigger in migration ``0005``).

Both functions need an ``AdminContext``, the proof that the administrator
check was made. The actor of a new row is taken from that context, not
from an argument: a caller cannot record somebody else as the actor.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditLog
from app.repositories.context import AdminContext, require_admin

MAX_PAGE_SIZE = 100
# One more than a page: the extra row answers "is there a next page?".
MAX_ROWS = MAX_PAGE_SIZE + 1


@dataclass(frozen=True)
class AuditEntry:
    id: int
    occurred_at: datetime
    actor_user_id: int
    actor_github_user_id: int
    action: str
    method: str
    route: str
    target_type: str | None
    target_id: int | None
    request_id: str


async def add_entry(
    session: AsyncSession,
    ctx: AdminContext,
    *,
    action: str,
    method: str,
    route: str,
    request_id: str,
    now: datetime,
    target_type: str | None = None,
    target_id: int | None = None,
) -> int:
    """Record that this administrator did ``action``. Returns the row's id."""
    require_admin(ctx)
    result = await session.execute(
        insert(AuditLog)
        .values(
            occurred_at=now,
            actor_user_id=ctx.user_id,
            actor_github_user_id=ctx.github_user_id,
            action=action,
            method=method,
            route=route,
            target_type=target_type,
            target_id=target_id,
            request_id=request_id,
        )
        .returning(AuditLog.id)
    )
    return int(result.scalar_one())


async def list_entries(
    session: AsyncSession,
    ctx: AdminContext,
    *,
    limit: int,
    before_id: int | None = None,
) -> list[AuditEntry]:
    """The newest entries first. ``before_id`` continues an earlier page."""
    require_admin(ctx)
    if type(limit) is not int or not 1 <= limit <= MAX_ROWS:
        raise ValueError("limit is out of range")
    statement = select(
        AuditLog.id,
        AuditLog.occurred_at,
        AuditLog.actor_user_id,
        AuditLog.actor_github_user_id,
        AuditLog.action,
        AuditLog.method,
        AuditLog.route,
        AuditLog.target_type,
        AuditLog.target_id,
        AuditLog.request_id,
    )
    if before_id is not None:
        statement = statement.where(AuditLog.id < before_id)
    rows = await session.execute(statement.order_by(AuditLog.id.desc()).limit(limit))
    return [
        AuditEntry(
            id=row.id,
            occurred_at=row.occurred_at,
            actor_user_id=row.actor_user_id,
            actor_github_user_id=row.actor_github_user_id,
            action=row.action,
            method=row.method,
            route=row.route,
            target_type=row.target_type,
            target_id=row.target_id,
            request_id=row.request_id,
        )
        for row in rows
    ]
