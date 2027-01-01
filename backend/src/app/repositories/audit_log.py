"""Queries for the ``audit_log`` table: add a row, read rows. Nothing else.

There is no function that changes or deletes a row, and the database
refuses both as well (trigger in migration ``0005``).

Who may write:

- ``add_entry``: an administrator of CodeSage, proven by an
  ``AdminContext``.
- ``add_repository_entry``: an administrator of ONE repository, proven by
  a ``RepoGrant`` that carries ``admin``, for something that was done to
  that repository outside the usual rules (consent withdrawn while GitHub
  could not confirm the permission). One action needs only ``write``: a
  review that somebody asked for again. Whoever may push can cause one anyway.


What CodeSage does by itself is written in ``system_audit``. This module answers
people, and nothing in here can be called by the system.

The actor of a new row is taken from the context or the grant, not from an
argument: a caller cannot record somebody else as the actor, and a
repository entry cannot name another repository than the grant's.

Reading needs an ``AdminContext``.
"""

from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.permissions import Permission, allows
from app.models import AuditLog, User
from app.repositories.context import (
    AdminContext,
    RepoGrant,
    require_admin,
    require_grant,
)

# What a repository entry points at.
REPOSITORY_TARGET = "repository"

RERUN_ACTION = "repository.review.rerun"
# What the grant has to carry. Every action that is not named here: admin.
_NEEDED = MappingProxyType({RERUN_ACTION: Permission.WRITE})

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
    old_value: str | None
    new_value: str | None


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
    old_value: str | None = None,
    new_value: str | None = None,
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
            old_value=old_value,
            new_value=new_value,
        )
        .returning(AuditLog.id)
    )
    return int(result.scalar_one())


async def add_repository_entry(
    session: AsyncSession,
    ctx: RepoGrant,
    *,
    action: str,
    method: str,
    route: str,
    request_id: str,
    now: datetime,
) -> int:
    """Record that the grant's user did ``action`` to the grant's
    repository. Returns the row's id.

    Runs in the caller's transaction, next to what it records: either both
    are stored or neither is.
    """
    grant = require_grant(session, ctx)
    needed = _NEEDED.get(action, Permission.ADMIN)
    if not allows(grant.permission, needed):
        raise TypeError(f"a repository entry needs a grant with {needed.value}")
    result = await session.execute(
        insert(AuditLog)
        .values(
            occurred_at=now,
            actor_user_id=grant.user_id,
            # GitHub's id of the actor is read from the user's own row.
            actor_github_user_id=select(User.github_user_id)
            .where(User.id == grant.user_id)
            .scalar_subquery(),
            action=action,
            method=method,
            route=route,
            target_type=REPOSITORY_TARGET,
            target_id=grant.repository_id,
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
    changes_only: bool = False,
) -> list[AuditEntry]:
    """The newest entries first. ``before_id`` continues an earlier page.

    ``changes_only``: those with values, so without what was only asked for.
    """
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
        AuditLog.old_value,
        AuditLog.new_value,
    )
    if before_id is not None:
        statement = statement.where(AuditLog.id < before_id)
    if changes_only:
        statement = statement.where(AuditLog.new_value.is_not(None))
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
            old_value=row.old_value,
            new_value=row.new_value,
        )
        for row in rows
    ]
