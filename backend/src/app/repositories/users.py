"""Queries for the ``users`` table.

Everything here runs inside the caller's transaction: the functions never
commit. The service decides what belongs together.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    and_,
    exists,
    func,
    literal_column,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User, UserCredential, UserSession
from app.repositories.context import SystemContext


@dataclass(frozen=True)
class GitHubProfile:
    """What GitHub says about an account at sign-in. No email, no token."""

    github_user_id: int
    login: str
    name: str | None
    avatar_url: str | None


def _require(ctx: SystemContext) -> None:
    if not isinstance(ctx, SystemContext):
        raise TypeError("a SystemContext is required")


async def upsert_github_user(
    session: AsyncSession, ctx: SystemContext, profile: GitHubProfile, now: datetime
) -> tuple[int, bool]:
    """Create the user, or refresh the labels of the existing one.

    Returns our user id and whether the row was created now.

    One statement (``INSERT ... ON CONFLICT DO UPDATE``), so two sign-ins of
    a new account at the same moment cannot both insert: the second waits
    for the first and then updates its row.

    The statement also leaves the user's row LOCKED until the transaction
    ends. Everything the caller does after it in the same transaction
    (storing tokens, creating a session, enforcing the session limit) is
    therefore done by one sign-in of this user at a time.

    It also asks for an access sync: a sign-in is the moment a user wants
    to see their repositories.
    """
    _require(ctx)
    values = {
        "github_login": profile.login,
        "name": profile.name,
        "avatar_url": profile.avatar_url,
        "last_login_at": now,
        "access_sync_requested_at": now,
    }
    # xmax is a system column: 0 for a row this statement inserted, the
    # updating transaction's id for a row it updated.
    created = literal_column("(xmax = 0)", Boolean).label("created")
    row = (
        await session.execute(
            insert(User)
            .values(github_user_id=profile.github_user_id, **values)
            .on_conflict_do_update(
                index_elements=[User.github_user_id],
                set_={**values, "updated_at": func.now()},
            )
            .returning(User.id, created)
        )
    ).one()
    return int(row.id), bool(row.created)


@dataclass(frozen=True)
class UserSyncState:
    """The parts of a user's row that the access sync decides with."""

    user_id: int
    github_user_id: int
    last_login_at: datetime
    access_synced_at: datetime | None


_SYNC_STATE = (
    User.id,
    User.github_user_id,
    User.last_login_at,
    User.access_synced_at,
)


def _sync_state(row: Any) -> UserSyncState | None:
    if row is None:
        return None
    return UserSyncState(
        user_id=row.id,
        github_user_id=row.github_user_id,
        last_login_at=row.last_login_at,
        access_synced_at=row.access_synced_at,
    )


async def lock_user(
    session: AsyncSession, ctx: SystemContext, user_id: int
) -> UserSyncState | None:
    """The user's row, locked until the transaction ends. ``None`` = no user.

    This is THE lock for a user's tokens and access rows. Sign-in, token
    refresh, access sync and revocation all take it first. They therefore
    run one after the other for one user, and they all lock in the same
    order (user, then tokens, then installations), which rules out
    deadlocks.

    ``FOR NO KEY UPDATE``: as strong as an UPDATE of ordinary columns
    needs, and it does not block inserts into tables that point at the
    user (a new session row, for example).
    """
    _require(ctx)
    row = (
        await session.execute(
            select(*_SYNC_STATE)
            .where(User.id == user_id)
            .with_for_update(key_share=True)
        )
    ).one_or_none()
    return _sync_state(row)


async def lock_user_by_github_id(
    session: AsyncSession, ctx: SystemContext, github_user_id: int
) -> UserSyncState | None:
    """Like ``lock_user``, found by GitHub's id (what a webhook names)."""
    _require(ctx)
    row = (
        await session.execute(
            select(*_SYNC_STATE)
            .where(User.github_user_id == github_user_id)
            .with_for_update(key_share=True)
        )
    ).one_or_none()
    return _sync_state(row)


async def request_access_sync(
    session: AsyncSession, ctx: SystemContext, github_user_id: int, now: datetime
) -> bool:
    """Note that this GitHub account's access should be synced soon.

    Returns False if the account never signed in here (nothing to sync).
    """
    _require(ctx)
    result = await session.execute(
        update(User)
        .where(User.github_user_id == github_user_id)
        .values(access_sync_requested_at=now)
        .returning(User.id)
    )
    return result.scalar_one_or_none() is not None


async def record_access_sync(
    session: AsyncSession, ctx: SystemContext, user_id: int, synced_at: datetime
) -> None:
    """A complete sync that STARTED at ``synced_at`` was stored."""
    _require(ctx)
    await session.execute(
        update(User)
        .where(User.id == user_id)
        .values(access_synced_at=synced_at, access_sync_retry_at=None)
    )


async def defer_access_sync(
    session: AsyncSession, ctx: SystemContext, user_id: int, retry_at: datetime
) -> None:
    """An attempt failed: not again before ``retry_at``."""
    _require(ctx)
    await session.execute(
        update(User).where(User.id == user_id).values(access_sync_retry_at=retry_at)
    )


async def clear_access_sync(
    session: AsyncSession, ctx: SystemContext, user_id: int
) -> None:
    """The user's GitHub access ended: there is nothing left to be fresh."""
    _require(ctx)
    await session.execute(
        update(User)
        .where(User.id == user_id)
        .values(
            access_synced_at=None,
            access_sync_requested_at=None,
            access_sync_retry_at=None,
        )
    )


def _has_live_session(now: datetime, idle_since: datetime) -> Any:
    return exists().where(
        UserSession.user_id == User.id,
        UserSession.revoked_at.is_(None),
        UserSession.expires_at > now,
        UserSession.last_seen_at > idle_since,
    )


def _is_due(now: datetime, synced_before: datetime, idle_since: datetime) -> Any:
    """THE rule for "this user's access should be synced now".

    All of this holds:

    - tokens are stored (without them GitHub cannot be asked),
    - a browser is signed in (nobody is looking otherwise; the next sign-in
      asks for a sync itself),
    - no waiting time after a failed attempt is running,
    - and the last complete sync is missing, older than ``synced_before``,
      or started before the latest request.
    """
    return and_(
        exists().where(UserCredential.user_id == User.id),
        _has_live_session(now, idle_since),
        or_(User.access_sync_retry_at.is_(None), User.access_sync_retry_at <= now),
        or_(
            User.access_synced_at.is_(None),
            User.access_synced_at < synced_before,
            User.access_synced_at < User.access_sync_requested_at,
        ),
    )


async def list_due_for_access_sync(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    now: datetime,
    synced_before: datetime,
    idle_since: datetime,
    limit: int,
) -> list[int]:
    """Ids of the users whose access should be synced now, most overdue first."""
    _require(ctx)
    rows = await session.execute(
        select(User.id)
        .where(_is_due(now, synced_before, idle_since))
        .order_by(User.access_synced_at.asc().nulls_first(), User.id)
        .limit(limit)
    )
    return [int(row.id) for row in rows]


async def is_due_for_access_sync(
    session: AsyncSession,
    ctx: SystemContext,
    user_id: int,
    *,
    now: datetime,
    synced_before: datetime,
    idle_since: datetime,
) -> bool:
    """Whether this one user is due right now. Same rule as the listing.

    A job asks this when it STARTS. Between "queued" and "started" another
    job may have synced the user, or failed and set a waiting time.
    """
    _require(ctx)
    row = await session.execute(
        select(User.id).where(
            User.id == user_id, _is_due(now, synced_before, idle_since)
        )
    )
    return row.scalar_one_or_none() is not None


@dataclass(frozen=True)
class AccessOverviewRow:
    """One user as the ``access-check`` command shows them. No names."""

    user_id: int
    github_user_id: int
    has_stored_grant: bool
    grant_expires_at: datetime | None
    renewable: bool
    signed_in_browsers: int
    access_synced_at: datetime | None
    access_sync_requested_at: datetime | None
    access_sync_retry_at: datetime | None


async def list_access_overview(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    now: datetime,
    idle_since: datetime,
    limit: int,
) -> list[AccessOverviewRow]:
    """The newest users with the state of their tokens and their sync."""
    _require(ctx)
    live = (
        select(func.count())
        .select_from(UserSession)
        .where(
            UserSession.user_id == User.id,
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > now,
            UserSession.last_seen_at > idle_since,
        )
        .scalar_subquery()
    )
    rows = await session.execute(
        select(
            User.id,
            User.github_user_id,
            User.access_synced_at,
            User.access_sync_requested_at,
            User.access_sync_retry_at,
            UserCredential.user_id.label("credential_user_id"),
            UserCredential.access_token_expires_at,
            UserCredential.refresh_token_expires_at,
            UserCredential.refresh_token_encrypted.is_not(None).label("renewable"),
            live.label("signed_in_browsers"),
        )
        .outerjoin(UserCredential, UserCredential.user_id == User.id)
        .order_by(User.last_login_at.desc(), User.id.desc())
        .limit(limit)
    )
    return [
        AccessOverviewRow(
            user_id=row.id,
            github_user_id=row.github_user_id,
            has_stored_grant=row.credential_user_id is not None,
            grant_expires_at=row.access_token_expires_at,
            renewable=bool(row.renewable),
            signed_in_browsers=int(row.signed_in_browsers),
            access_synced_at=row.access_synced_at,
            access_sync_requested_at=row.access_sync_requested_at,
            access_sync_retry_at=row.access_sync_retry_at,
        )
        for row in rows
    ]
