"""Queries for the ``installations`` and ``repositories`` tables.

Everything here runs inside the caller's transaction: the functions never
commit. The service decides what belongs together.

Event clocks
------------
GitHub does not promise to deliver events in order, a job can fail and be
redelivered much later, and several jobs run at the same time. So every
change that grants or removes access carries a *clock*:

    (GitHub's `updated_at` of the installation, our time of first arrival)

compared left to right. A row remembers the clock of the last change that
was applied to it, and only ever moves forward:

    grant   is applied only if its clock is NEWER than the row's
    removal is applied if its clock is newer, or equal while the row is
            still active (a tie goes to the removal)

An old "added" event can therefore never undo a newer "removed" one.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    and_,
    any_,
    case,
    delete,
    false,
    func,
    literal,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Installation, Repository
from app.repositories.context import SystemContext

# Rows per INSERT statement (one statement has a limit on bound values).
_CHUNK = 500


@dataclass(frozen=True, order=True)
class EventClock:
    """When did the change happen? Compared field by field, in this order."""

    github_at: datetime
    received_at: datetime


@dataclass(frozen=True)
class InstallationSnapshot:
    """What an event says about an installation."""

    github_installation_id: int
    account_id: int
    account_login: str
    account_type: str
    repository_selection: str
    github_updated_at: datetime


@dataclass(frozen=True)
class RepositorySnapshot:
    """What an event says about a repository."""

    github_repository_id: int
    full_name: str
    private: bool


@dataclass(frozen=True)
class SeenRepository:
    """Which row, and what was in it before."""

    repository_id: int
    was_private: bool
    was_approved: bool


class SyntheticCleanupRefusedError(RuntimeError):
    """The records to delete are not exactly the expected test records."""


def _require(ctx: SystemContext) -> None:
    if not isinstance(ctx, SystemContext):
        raise TypeError("a SystemContext is required")


async def lock_installation(
    session: AsyncSession, ctx: SystemContext, snapshot: InstallationSnapshot
) -> tuple[Installation, bool]:
    """Return the installation's row, locked, creating it if it is unknown.

    The lock (``SELECT ... FOR UPDATE``) is held until the transaction ends.
    Two jobs for the same installation therefore run one after the other,
    never interleaved. The second value is True if the row was created now.
    """
    _require(ctx)
    # ON CONFLICT DO NOTHING: if another job inserts the same installation
    # at the same moment, one INSERT wins and the other simply inserts
    # nothing instead of failing.
    inserted = await session.execute(
        insert(Installation)
        .values(
            github_installation_id=snapshot.github_installation_id,
            account_id=snapshot.account_id,
            account_login=snapshot.account_login,
            account_type=snapshot.account_type,
            repository_selection=snapshot.repository_selection,
            github_updated_at=snapshot.github_updated_at,
        )
        .on_conflict_do_nothing(index_elements=[Installation.github_installation_id])
        .returning(Installation.id)
    )
    created = inserted.scalar_one_or_none() is not None
    row = (
        await session.execute(
            select(Installation)
            .where(
                Installation.github_installation_id == snapshot.github_installation_id
            )
            .with_for_update()
            # Re-read the columns even if the session saw this row before.
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return row, created


async def apply_repository_access(
    session: AsyncSession,
    ctx: SystemContext,
    installation: Installation,
    repositories: Sequence[RepositorySnapshot],
    *,
    granted: bool,
    clock: EventClock,
    now: datetime,
) -> int:
    """Grant or remove access to repositories. Returns how many rows changed.

    One statement inserts unknown repositories and updates known ones
    (``INSERT ... ON CONFLICT DO UPDATE``, an "upsert"). The ``WHERE`` of the
    update is the clock rule from the module docstring, so the comparison
    and the change happen atomically inside PostgreSQL.

    A removal of a repository we have never seen still inserts a row, marked
    as removed, so that an older "added" event arriving later is refused.
    """
    _require(ctx)
    # Always the same order, so two of these statements cannot deadlock each
    # other. (A whole event locks more: see `end_agreements`.)
    ordered = sorted(
        {item.github_repository_id: item for item in repositories}.values(),
        key=lambda item: item.github_repository_id,
    )
    changed = 0
    for start in range(0, len(ordered), _CHUNK):
        rows: list[dict[str, Any]] = [
            {
                "github_repository_id": item.github_repository_id,
                "installation_id": installation.id,
                "full_name": item.full_name,
                "private": item.private,
                "removed_at": None if granted else now,
                "access_github_at": clock.github_at,
                "access_received_at": clock.received_at,
                "agreements_void_until": clock.received_at if granted else None,
            }
            for item in ordered[start : start + _CHUNK]
        ]
        statement = insert(Repository).values(rows)
        # `excluded` is PostgreSQL's name for "the row I tried to insert".
        new = statement.excluded
        same_installation = Repository.installation_id == new.installation_id
        stored_clock = tuple_(
            Repository.access_github_at, Repository.access_received_at
        )
        new_clock = tuple_(new.access_github_at, new.access_received_at)
        values: dict[str, Any] = {
            "full_name": new.full_name,
            # Unless we have heard of this alone more recently.
            "private": case(
                (
                    Repository.visibility_received_at > new.access_received_at,
                    Repository.private,
                ),
                else_=new.private,
            ),
            "access_github_at": new.access_github_at,
            "access_received_at": new.access_received_at,
            "updated_at": func.now(),
        }
        if granted:
            values |= {
                "installation_id": new.installation_id,
                "removed_at": None,
                # A repository that arrives under another installation
                # starts with both switches off. An event never turns one
                # ON.
                "reviews_enabled": case(
                    (same_installation, Repository.reviews_enabled), else_=false()
                ),
                # Off in every case: a repository that is added was not
                # here before, whether or not we heard of its leaving. The
                # reviews need no such line: they end with the consents of
                # the earlier stay (consents.end_invalid_consents).
                "sandbox_approved": False,
                # GREATEST ignores NULL.
                "agreements_void_until": func.greatest(
                    Repository.agreements_void_until, new.agreements_void_until
                ),
            }
            condition = stored_clock < new_clock
        else:
            values |= {
                # Keep the time of the first removal.
                "removed_at": func.coalesce(Repository.removed_at, new.removed_at),
                "reviews_enabled": False,
                "sandbox_approved": False,
            }
            # Only the installation that owns the row may remove it.
            condition = and_(
                same_installation,
                or_(
                    stored_clock < new_clock,
                    and_(stored_clock == new_clock, Repository.removed_at.is_(None)),
                ),
            )
        result = await session.execute(
            statement.on_conflict_do_update(
                index_elements=[Repository.github_repository_id],
                set_=values,
                where=condition,
            ).returning(Repository.id)
        )
        changed += len(result.all())
    return changed


async def end_agreements(
    session: AsyncSession,
    ctx: SystemContext,
    installation: Installation,
    *,
    until: datetime | None,
    only: Sequence[int] | None = None,
    elsewhere: bool = False,
) -> int:
    """Take back the sandbox approvals, and void what was agreed up to
    ``until`` (``None``: that moment is on record already). Returns how many
    approvals ended.

    Of all repositories of the installation, or (``only``) of those with
    these GitHub ids. ``elsewhere``: of those named in ``only`` that belong
    to ANOTHER installation.

    For the events that apply_repository_access does not see: a suspension,
    and news that comes too late to change where a repository is. An
    approval has no date to compare, so it ends in every case.

    Two events of different installations about each other's repositories may
    lock rows in opposite orders. PostgreSQL then stops one of them; it is
    rolled back whole and tried again like any failed delivery.
    """
    _require(ctx)
    if elsewhere and only is None:
        raise ValueError("say which repositories")
    here = Repository.installation_id == installation.id
    conditions = [~here if elsewhere else here]
    if only is not None:
        # One array, one bound value, however many repositories.
        conditions.append(
            Repository.github_repository_id
            == any_(literal(list(only), ARRAY(BigInteger)))
        )
    if until is None:
        conditions.append(Repository.sandbox_approved.is_(True))
    concerned = await session.execute(
        select(Repository.id, Repository.sandbox_approved)
        .where(*conditions)
        .order_by(Repository.id)
        .with_for_update(key_share=True)
    )
    approved = sum(row.sandbox_approved for row in concerned)
    values: dict[str, Any] = {"sandbox_approved": False, "updated_at": func.now()}
    if until is not None:
        values["agreements_void_until"] = func.greatest(
            Repository.agreements_void_until, until
        )
    await session.execute(update(Repository).where(*conditions).values(**values))
    return approved


async def set_visibility(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    github_installation_id: int,
    github_repository_id: int,
    private: bool,
    clock: EventClock,
) -> SeenRepository | None:
    """GitHub says that this repository is public, or that it is private now.

    Public ends the sandbox approval, in every case: also if the news is late, the
    repository WAS public in between. Private never gives one. ``private`` itself only
    follows news that is newer than all we have heard.

    ``None``: nothing was written. There is no such repository under this installation,
    or it was all known.
    """
    _require(ctx)
    row = (
        await session.execute(
            select(
                Repository.id,
                Repository.private,
                Repository.sandbox_approved,
                Repository.access_received_at,
                Repository.visibility_github_at,
                Repository.visibility_received_at,
            )
            .join(Installation, Installation.id == Repository.installation_id)
            .where(
                Repository.github_repository_id == github_repository_id,
                Installation.github_installation_id == github_installation_id,
            )
            # Until the end of the transaction. Whoever takes an approval or gives
            # one waits, and then sees what was written here.
            .with_for_update(of=Repository, key_share=True)
        )
    ).one_or_none()
    if row is None:
        return None
    is_news = clock.received_at > row.access_received_at and (
        row.visibility_github_at is None
        or clock > EventClock(row.visibility_github_at, row.visibility_received_at)
    )
    values: dict[str, Any] = {}
    if is_news:
        values |= {
            "private": private,
            "visibility_github_at": clock.github_at,
            "visibility_received_at": clock.received_at,
        }
    if not private and row.sandbox_approved:
        values["sandbox_approved"] = False
    if not values:
        return None
    await session.execute(
        update(Repository)
        .where(Repository.id == row.id)
        .values(**values, updated_at=func.now())
    )
    return SeenRepository(row.id, row.private, row.sandbox_approved)


async def remove_all_repositories(
    session: AsyncSession, ctx: SystemContext, installation: Installation, now: datetime
) -> int:
    """The App was uninstalled: every repository of the installation is gone."""
    _require(ctx)
    result = await session.execute(
        update(Repository)
        .where(
            Repository.installation_id == installation.id,
            Repository.removed_at.is_(None),
        )
        .values(
            removed_at=now,
            reviews_enabled=False,
            sandbox_approved=False,
            updated_at=func.now(),
        )
        .returning(Repository.id)
    )
    return len(result.all())


async def get_installation(
    session: AsyncSession, ctx: SystemContext, github_installation_id: int
) -> Installation | None:
    _require(ctx)
    return (
        await session.execute(
            select(Installation).where(
                Installation.github_installation_id == github_installation_id
            )
        )
    ).scalar_one_or_none()


async def active_installation_ids(
    session: AsyncSession, ctx: SystemContext, github_installation_ids: Sequence[int]
) -> set[int]:
    """Which of these GitHub installation ids are known here and usable:
    neither uninstalled nor suspended."""
    _require(ctx)
    if not github_installation_ids:
        return set()
    rows = await session.execute(
        select(Installation.github_installation_id).where(
            Installation.github_installation_id.in_(list(github_installation_ids)),
            Installation.uninstalled_at.is_(None),
            Installation.suspended_at.is_(None),
        )
    )
    return {int(row.github_installation_id) for row in rows}


async def list_repositories(
    session: AsyncSession, ctx: SystemContext, installation: Installation
) -> list[Repository]:
    """Every repository row of an installation, removed ones included."""
    _require(ctx)
    result = await session.execute(
        select(Repository)
        .where(Repository.installation_id == installation.id)
        .order_by(Repository.github_repository_id)
    )
    return list(result.scalars())


async def delete_synthetic_records(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    github_installation_id: int,
    account_id: int,
    account_login: str,
    github_repository_ids: Sequence[int],
) -> tuple[int, int]:
    """Delete the records of the manual check, and nothing else.

    The installation is deleted only if its GitHub id, its account id AND
    its account login are all the test values. Of its repositories only the
    listed ids are deleted; if it has any other repository, nothing is
    deleted at all. Returns (installations deleted, repositories deleted).
    """
    _require(ctx)
    row = (
        await session.execute(
            select(Installation)
            .where(
                Installation.github_installation_id == github_installation_id,
                Installation.account_id == account_id,
                Installation.account_login == account_login,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        return 0, 0
    deleted = await session.execute(
        delete(Repository)
        .where(
            Repository.installation_id == row.id,
            Repository.github_repository_id.in_(list(github_repository_ids)),
        )
        .returning(Repository.id)
    )
    repositories = len(deleted.all())
    others = (
        await session.execute(
            select(func.count())
            .select_from(Repository)
            .where(Repository.installation_id == row.id)
        )
    ).scalar_one()
    if others:
        # Raising rolls the caller's transaction back: nothing was deleted.
        raise SyntheticCleanupRefusedError(
            "the test installation has repositories that the check did not create"
        )
    await session.execute(delete(Installation).where(Installation.id == row.id))
    return 1, repositories
