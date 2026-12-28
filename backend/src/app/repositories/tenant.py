"""What a signed-in user may read: the tenant-scoped queries.

Every function here acts for ONE user and can only ever return what that
user may see right now. There is no function that takes a bare repository
id and returns its data.

Two ways keep "may this user?" and "read it" from drifting apart:

1. ``authorize_repository`` LOCKS the user's access row, then checks it,
   and only then issues a ``RepoGrant``. Whoever wants to take the access
   away (a revocation, an uninstall, a sync that lowers the permission)
   has to change or delete exactly that row and therefore waits until the
   reading transaction is over. The grant is true for as long as it lives.
2. Every read repeats the access conditions in its own statement
   (``effective_rows``). One statement sees one consistent snapshot, so
   even without the lock a read cannot return a repository the user lost.

Nothing here commits; the service owns the transaction.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import Row, Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.permissions import Permission
from app.models import RepoAccess, Repository, User
from app.repositories.context import (
    RepoGrant,
    UserContext,
    issue_repo_grant,
    require_grant,
    require_user,
)
from app.repositories.repo_access import effective_rows
from app.repositories.reviews import reviews_allowed

MAX_PAGE_SIZE = 100
# One more than a page: the extra row answers "is there a next page?".
MAX_ROWS = MAX_PAGE_SIZE + 1


class Denial(StrEnum):
    """Why no grant was issued. For the log only, never for the caller."""

    # No row for this user and repository (or no such repository).
    NO_ACCESS_ROW = "no_access_row"
    # A row exists but does not count: sync too old, a leftover, repository
    # removed or moved, installation suspended or uninstalled.
    NOT_EFFECTIVE = "not_effective"
    PERMISSION_TOO_LOW = "permission_too_low"


@dataclass(frozen=True)
class VisibleRepository:
    """One repository as its user may see it. Labels and flags, no content."""

    repository_id: int
    github_repository_id: int
    full_name: str
    private: bool
    permission: Permission
    # Whether reviews may run: switched on AND a consent that counts for
    # the current text. Without a ``current_version`` it is always False.
    reviews_enabled: bool


def _visible(
    user_id: int, fresh_after: datetime, current_version: str | None
) -> Select[*tuple[Any, ...]]:
    """The user's effective rows, with the columns a user may see."""
    return effective_rows(user_id, fresh_after).with_only_columns(
        Repository.id,
        Repository.github_repository_id,
        Repository.full_name,
        Repository.private,
        RepoAccess.permission,
        # Not the stored switch: whether reviews may run (the one gate).
        reviews_allowed(current_version).label("reviews_enabled"),
    )


def _as_visible(row: Row[Any]) -> VisibleRepository | None:
    permission = Permission.parse(row.permission)
    if permission is None:
        # A value the database should never hold. No permission, no row.
        return None
    return VisibleRepository(
        repository_id=row.id,
        github_repository_id=row.github_repository_id,
        full_name=row.full_name,
        private=row.private,
        permission=permission,
        reviews_enabled=row.reviews_enabled,
    )


async def authorize_repository(
    session: AsyncSession,
    ctx: UserContext,
    repository_id: int,
    *,
    needed: Permission,
    fresh_after: datetime,
) -> RepoGrant | Denial:
    """Check this user's access to one repository; a grant or the reason.

    Lock first, then look:

    1. ``SELECT ... FOR SHARE`` on the user's access row. If somebody is
       changing the row right now, this waits and then sees the result.
       From here on nobody can change or delete it until the transaction
       ends. Other readers are not held up (share locks get along).
    2. A second statement checks everything that makes the row count. It
       starts after the lock is held, so what it sees about the row cannot
       change any more.

    The only lock taken is on a ``repo_access`` row, and nothing is waited
    for afterwards, so this cannot be part of a deadlock.
    """
    require_user(ctx)
    locked = await session.execute(
        select(RepoAccess.repository_id)
        .where(
            RepoAccess.user_id == ctx.user_id,
            RepoAccess.repository_id == repository_id,
        )
        .with_for_update(read=True)
    )
    if locked.first() is None:
        return Denial.NO_ACCESS_ROW
    found = await session.execute(
        effective_rows(ctx.user_id, fresh_after)
        .with_only_columns(RepoAccess.repository_id, RepoAccess.permission)
        .where(RepoAccess.repository_id == repository_id)
    )
    row = found.one_or_none()
    if row is None:
        return Denial.NOT_EFFECTIVE
    grant = issue_repo_grant(
        session,
        user_id=ctx.user_id,
        repository_id=row.repository_id,
        held=row.permission,
        needed=needed,
        fresh_after=fresh_after,
    )
    return grant if grant is not None else Denial.PERMISSION_TOO_LOW


async def get_repository(
    session: AsyncSession, ctx: RepoGrant, *, current_version: str | None = None
) -> VisibleRepository | None:
    """The repository of a grant, as its user may see it.

    Takes no repository id: the grant says which one. The access conditions
    are part of the statement again; ``None`` means they no longer hold
    (which the lock behind the grant should make impossible, except when a
    repository moved to another installation in the meantime).
    """
    require_grant(session, ctx)
    found = await session.execute(
        _visible(ctx.user_id, ctx.fresh_after, current_version).where(
            RepoAccess.repository_id == ctx.repository_id
        )
    )
    row = found.one_or_none()
    return None if row is None else _as_visible(row)


async def list_repositories(
    session: AsyncSession,
    ctx: UserContext,
    *,
    fresh_after: datetime,
    limit: int,
    after_id: int | None = None,
    current_version: str | None = None,
) -> list[VisibleRepository]:
    """The repositories this user may see right now, by id, one page.

    One statement: the access conditions and the data come from the same
    snapshot. ``after_id`` continues after the last id of the page before
    ("keyset" paging: no row is skipped or repeated when rows come and go).
    """
    require_user(ctx)
    if type(limit) is not int or not 1 <= limit <= MAX_ROWS:
        raise ValueError("limit is out of range")
    statement = _visible(ctx.user_id, fresh_after, current_version)
    if after_id is not None:
        statement = statement.where(Repository.id > after_id)
    rows = await session.execute(statement.order_by(Repository.id).limit(limit))
    return [visible for row in rows if (visible := _as_visible(row)) is not None]


async def access_synced_at(session: AsyncSession, ctx: UserContext) -> datetime | None:
    """Start of this user's last complete access sync (``None`` = none)."""
    require_user(ctx)
    found = await session.execute(
        select(User.access_synced_at).where(User.id == ctx.user_id)
    )
    return found.scalar_one_or_none()
