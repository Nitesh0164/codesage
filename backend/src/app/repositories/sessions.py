"""Queries for the ``sessions`` table.

Only the SHA-256 hash of a session token passes through here, never the
token. Every "now" is handed in by the caller, so tests can move the clock.

Everything runs inside the caller's transaction: the functions never commit.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User, UserSession
from app.repositories.context import SystemContext


@dataclass(frozen=True)
class ActiveSession:
    """A valid session together with the user it belongs to."""

    session_id: int
    user_id: int
    github_user_id: int
    github_login: str
    name: str | None
    avatar_url: str | None
    last_seen_at: datetime
    expires_at: datetime
    # Start of the user's last complete access sync (None = never).
    access_synced_at: datetime | None = None


def _require(ctx: SystemContext) -> None:
    if not isinstance(ctx, SystemContext):
        raise TypeError("a SystemContext is required")


async def create_session(
    session: AsyncSession,
    ctx: SystemContext,
    user_id: int,
    token_sha256: bytes,
    now: datetime,
    expires_at: datetime,
) -> int:
    _require(ctx)
    row = UserSession(
        user_id=user_id,
        token_sha256=token_sha256,
        created_at=now,
        last_seen_at=now,
        expires_at=expires_at,
    )
    session.add(row)
    await session.flush()
    return row.id


async def find_active_session(
    session: AsyncSession,
    ctx: SystemContext,
    token_sha256: bytes,
    now: datetime,
    idle_since: datetime,
) -> ActiveSession | None:
    """The session with this token hash, if it is still valid at ``now``.

    Not revoked, not expired, and used after ``idle_since``. One indexed
    lookup; the user's labels come along in the same query.
    """
    _require(ctx)
    row = (
        await session.execute(
            select(
                UserSession.id,
                UserSession.user_id,
                UserSession.last_seen_at,
                UserSession.expires_at,
                User.github_user_id,
                User.github_login,
                User.name,
                User.avatar_url,
                User.access_synced_at,
            )
            .join(User, User.id == UserSession.user_id)
            .where(
                UserSession.token_sha256 == token_sha256,
                UserSession.revoked_at.is_(None),
                UserSession.expires_at > now,
                UserSession.last_seen_at > idle_since,
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return ActiveSession(
        session_id=row.id,
        user_id=row.user_id,
        github_user_id=row.github_user_id,
        github_login=row.github_login,
        name=row.name,
        avatar_url=row.avatar_url,
        last_seen_at=row.last_seen_at,
        expires_at=row.expires_at,
        access_synced_at=row.access_synced_at,
    )


async def touch_session(
    session: AsyncSession,
    ctx: SystemContext,
    session_id: int,
    now: datetime,
    stale_before: datetime,
) -> bool:
    """Record that the session was used, unless that was recorded recently.

    The condition is part of the UPDATE, so many requests at the same moment
    cause one write, not one each. Returns True if a row was written.
    """
    _require(ctx)
    result = await session.execute(
        update(UserSession)
        .where(
            UserSession.id == session_id,
            UserSession.revoked_at.is_(None),
            UserSession.last_seen_at < stale_before,
        )
        .values(last_seen_at=now)
        .returning(UserSession.id)
    )
    return result.scalar_one_or_none() is not None


async def revoke_session(
    session: AsyncSession, ctx: SystemContext, token_sha256: bytes, now: datetime
) -> int | None:
    """End the session with this token hash. Returns its user's id, or
    ``None`` if there was no session left to end."""
    _require(ctx)
    result = await session.execute(
        update(UserSession)
        .where(
            UserSession.token_sha256 == token_sha256,
            UserSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
        .returning(UserSession.user_id)
    )
    return result.scalar_one_or_none()


async def revoke_user_sessions(
    session: AsyncSession,
    ctx: SystemContext,
    user_id: int,
    now: datetime,
    created_until: datetime | None = None,
) -> int:
    """End every session of one user, in every browser. Returns how many.

    With ``created_until``, sessions created after that time are left
    alone: they belong to a sign-in that happened later than the event
    which ends the others.
    """
    _require(ctx)
    conditions = [UserSession.user_id == user_id, UserSession.revoked_at.is_(None)]
    if created_until is not None:
        conditions.append(UserSession.created_at <= created_until)
    result = await session.execute(
        update(UserSession)
        .where(*conditions)
        .values(revoked_at=now)
        .returning(UserSession.id)
    )
    return len(result.scalars().all())


async def revoke_sessions_over_limit(
    session: AsyncSession, ctx: SystemContext, user_id: int, keep: int, now: datetime
) -> int:
    """End all but the ``keep`` newest sessions of one user. Returns how many.

    The caller must hold the lock on the user's row (``upsert_github_user``
    takes it). Without it, two sign-ins at the same moment could each count
    the sessions before the other one's was committed, and the limit would
    be exceeded.
    """
    _require(ctx)
    over_limit = (
        select(UserSession.id)
        .where(
            UserSession.user_id == user_id,
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > now,
        )
        # Newest first; the id breaks a tie between equal timestamps.
        .order_by(UserSession.created_at.desc(), UserSession.id.desc())
        .offset(keep)
    )
    result = await session.execute(
        update(UserSession)
        .where(UserSession.id.in_(over_limit))
        .values(revoked_at=now)
        .returning(UserSession.id)
    )
    return len(result.scalars().all())


async def purge_ended_sessions(
    session: AsyncSession, ctx: SystemContext, ended_before: datetime
) -> int:
    """Delete sessions that expired or were revoked before ``ended_before``."""
    _require(ctx)
    result = await session.execute(
        delete(UserSession)
        .where(
            or_(
                UserSession.expires_at < ended_before,
                UserSession.revoked_at < ended_before,
            )
        )
        .returning(UserSession.id)
    )
    return len(result.scalars().all())
