"""Queries for the ``repo_access`` table.

Writing: the access sync replaces ALL rows of one user in one go
(``replace_user_access``); events that take access away delete rows.
Reading: ``effective_access`` is the one place that says what a user may
see right now. It checks freshness and the state of the repository and its
installation in the same query, so a caller cannot forget one of them.

Everything runs inside the caller's transaction: the functions never commit.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Select, and_, delete, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Installation, RepoAccess, Repository, User
from app.repositories.context import SystemContext

_CHUNK = 500


@dataclass(frozen=True)
class AccessGrant:
    """GitHub says: through this installation, the user has this permission
    on this repository. All three ids are GitHub's, not ours."""

    github_installation_id: int
    github_repository_id: int
    permission: str


@dataclass(frozen=True)
class ReplaceResult:
    # Rows the user has after the sync.
    granted: int
    # Rows the user had before and has no longer.
    removed: int
    # Grants that were not stored: the repository or its installation is
    # unknown here, removed, suspended, or belongs to another installation.
    skipped: int


@dataclass(frozen=True)
class EffectiveAccess:
    repository_id: int
    github_repository_id: int
    permission: str


def _require(ctx: SystemContext) -> None:
    if not isinstance(ctx, SystemContext):
        raise TypeError("a SystemContext is required")


async def replace_user_access(
    session: AsyncSession,
    ctx: SystemContext,
    user_id: int,
    grants: Sequence[AccessGrant],
    synced_at: datetime,
) -> ReplaceResult:
    """Make the user's rows equal to ``grants``. Nobody else's rows change.

    The caller holds the lock on the user's row, so one sync of this user
    writes at a time.

    Three steps, all in the caller's transaction:

    1. Lock the installations involved ``FOR SHARE``. A webhook that
       suspends or uninstalls one of them, or removes a repository from it,
       holds that row ``FOR UPDATE`` and therefore runs either completely
       before this (its result is seen in step 2) or completely after (it
       then deletes what was written here). Never in between.
    2. Write a row for every grant whose repository is known, not removed,
       and belongs to exactly the installation GitHub listed it under.
    3. Delete every row of the user that step 2 did not write. They are
       recognised by their older ``synced_at``.
    """
    _require(ctx)
    ordered = sorted(
        {grant.github_repository_id: grant for grant in grants}.values(),
        key=lambda grant: grant.github_repository_id,
    )
    listed = sorted({grant.github_installation_id for grant in ordered})
    active: dict[int, int] = {}
    if listed:
        rows = await session.execute(
            select(Installation.id, Installation.github_installation_id)
            .where(
                Installation.github_installation_id.in_(listed),
                Installation.uninstalled_at.is_(None),
                Installation.suspended_at.is_(None),
            )
            # Always in the same order, so two syncs cannot wait on each other.
            .order_by(Installation.id)
            .with_for_update(read=True)
        )
        active = {row.github_installation_id: row.id for row in rows}

    granted = 0
    for start in range(0, len(ordered), _CHUNK):
        chunk = ordered[start : start + _CHUNK]
        known = await session.execute(
            select(
                Repository.id,
                Repository.github_repository_id,
                Repository.installation_id,
            ).where(
                Repository.github_repository_id.in_(
                    [grant.github_repository_id for grant in chunk]
                ),
                Repository.removed_at.is_(None),
            )
        )
        repositories = {row.github_repository_id: row for row in known}
        values: list[dict[str, Any]] = []
        for grant in chunk:
            repository = repositories.get(grant.github_repository_id)
            installation_id = active.get(grant.github_installation_id)
            if (
                repository is None
                or installation_id is None
                or repository.installation_id != installation_id
            ):
                continue
            values.append(
                {
                    "user_id": user_id,
                    "repository_id": repository.id,
                    "installation_id": installation_id,
                    "permission": grant.permission,
                    "synced_at": synced_at,
                }
            )
        if not values:
            continue
        statement = insert(RepoAccess).values(values)
        new = statement.excluded
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=[RepoAccess.user_id, RepoAccess.repository_id],
                set_={
                    "installation_id": new.installation_id,
                    "permission": new.permission,
                    "synced_at": new.synced_at,
                },
            )
        )
        granted += len(values)

    removed = await session.execute(
        delete(RepoAccess)
        .where(RepoAccess.user_id == user_id, RepoAccess.synced_at != synced_at)
        .returning(RepoAccess.repository_id)
    )
    return ReplaceResult(
        granted=granted,
        removed=len(removed.all()),
        skipped=len(ordered) - granted,
    )


async def delete_user_access(
    session: AsyncSession, ctx: SystemContext, user_id: int
) -> int:
    """The user may see nothing any more. Returns how many rows went."""
    _require(ctx)
    result = await session.execute(
        delete(RepoAccess)
        .where(RepoAccess.user_id == user_id)
        .returning(RepoAccess.repository_id)
    )
    return len(result.all())


async def delete_repository_access(
    session: AsyncSession, ctx: SystemContext, user_id: int, repository_id: int
) -> int:
    """This user may not see this one repository any more. Returns 0 or 1.

    For the one case where CodeSage learns between two syncs that a stored
    row says too much: GitHub was asked about exactly this user and this
    repository and said no (``app.services.admin_check``). The next sync
    writes whatever GitHub says then.
    """
    _require(ctx)
    result = await session.execute(
        delete(RepoAccess)
        .where(
            RepoAccess.user_id == user_id,
            RepoAccess.repository_id == repository_id,
        )
        .returning(RepoAccess.repository_id)
    )
    return len(result.all())


async def delete_installation_access(
    session: AsyncSession,
    ctx: SystemContext,
    installation_id: int,
    *,
    all_repositories: bool,
) -> int:
    """Take away what an installation event took away, for every user.

    ``all_repositories=True``: the installation was suspended or
    uninstalled; nobody keeps access through it. Otherwise only the rows of
    its repositories that are marked as removed are deleted.
    """
    _require(ctx)
    repositories = select(Repository.id).where(
        Repository.installation_id == installation_id
    )
    if all_repositories:
        condition = or_(
            RepoAccess.installation_id == installation_id,
            RepoAccess.repository_id.in_(repositories),
        )
    else:
        condition = RepoAccess.repository_id.in_(
            repositories.where(Repository.removed_at.is_not(None))
        )
    result = await session.execute(
        delete(RepoAccess).where(condition).returning(RepoAccess.repository_id)
    )
    return len(result.all())


async def delete_expired_access(
    session: AsyncSession, ctx: SystemContext, fresh_after: datetime
) -> int:
    """Delete rows written by a sync that started at or before ``fresh_after``.

    Such rows already count for nothing (see ``effective_access``).
    Deleting them as well means that even a query written without the
    freshness check cannot find them.

    The condition looks at the row's OWN ``synced_at`` on purpose, not at
    the user's. If a sync refreshes a row while this statement is waiting
    for it, PostgreSQL checks the condition again on the new version of the
    row, finds it fresh and leaves it alone.
    """
    _require(ctx)
    result = await session.execute(
        delete(RepoAccess)
        .where(RepoAccess.synced_at <= fresh_after)
        .returning(RepoAccess.repository_id)
    )
    return len(result.all())


def effective_rows(user_id: int, fresh_after: datetime) -> Select[Any]:
    """The rows of ``repo_access`` that count for this user right now.

    THE definition of "has access". Every query that decides or lists what
    a user may see is built on this one statement (a test checks that), so
    the conditions exist exactly once. The caller adds columns and further
    filters; it cannot remove a condition.

    A row counts only if every condition in the module docstring of
    ``app.models.repo_access`` holds. Anything else, including a sync that
    is older than ``fresh_after``, gives no access ("fail closed").
    """
    return (
        select(RepoAccess.repository_id)
        .join(User, User.id == RepoAccess.user_id)
        .join(
            Repository,
            and_(
                Repository.id == RepoAccess.repository_id,
                # Still the installation the row was listed under.
                Repository.installation_id == RepoAccess.installation_id,
            ),
        )
        .join(Installation, Installation.id == RepoAccess.installation_id)
        .where(
            RepoAccess.user_id == user_id,
            User.access_synced_at > fresh_after,
            # Written by the user's last complete sync, not a leftover.
            RepoAccess.synced_at == User.access_synced_at,
            Repository.removed_at.is_(None),
            Installation.uninstalled_at.is_(None),
            Installation.suspended_at.is_(None),
        )
    )


async def effective_access(
    session: AsyncSession, ctx: SystemContext, user_id: int, fresh_after: datetime
) -> list[EffectiveAccess]:
    """What this user may see right now, and with which permission.

    For system code (the access sync's own checks, commands). Requests of
    signed-in users go through ``app.repositories.tenant`` instead.
    """
    _require(ctx)
    rows = await session.execute(
        effective_rows(user_id, fresh_after)
        .with_only_columns(
            RepoAccess.repository_id,
            Repository.github_repository_id,
            RepoAccess.permission,
        )
        .order_by(RepoAccess.repository_id)
    )
    return [
        EffectiveAccess(
            repository_id=row.repository_id,
            github_repository_id=row.github_repository_id,
            permission=row.permission,
        )
        for row in rows
    ]
