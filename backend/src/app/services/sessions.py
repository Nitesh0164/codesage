"""Login sessions after sign-in: who is this request from, and sign-out.

    authenticate(cookie value)  -> the signed-in user, or None
    sign_out(cookie value)      -> the session is over, at once
    purge()                     -> delete sessions that ended long ago

A session is a row in PostgreSQL, looked up by the SHA-256 hash of the
token in the cookie. That is one indexed query per request, and it is what
makes sign-out real: the row is marked revoked, and the very next request
with the old cookie is refused. A signed token that the server does not
look up (a JWT) could not be taken back before it expires.

Two time limits (see ``app.models.user_session``): a fixed maximum age,
set when the session is created, and an idle limit, checked against the
time the session was last used. "Last used" is written at most once every
few minutes, not on every request.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

import structlog
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.session_tokens import (
    csrf_token_for,
    is_well_formed,
    session_token_hash,
)
from app.core.clock import Clock, utc_now
from app.core.errors import ServiceUnavailableError
from app.repositories import sessions
from app.repositories.context import SystemContext

log = structlog.get_logger(__name__)

AUTHENTICATION = SystemContext("session_authentication")
SIGN_OUT = SystemContext("sign_out")
CLEAN_UP = SystemContext("session_clean_up")

# "Last used" is accurate to this. Smaller = more writes, larger = a session
# may live this much longer than the idle limit says.
TOUCH_INTERVAL = timedelta(minutes=5)

# Ended sessions are kept this long (to answer "when did I sign out?")
# and then deleted.
KEEP_ENDED_FOR = timedelta(days=7)


@dataclass(frozen=True)
class SignedInUser:
    """The user behind a request, as the session says."""

    user_id: int
    github_user_id: int
    login: str
    name: str | None
    avatar_url: str | None
    session_expires_at: datetime
    # What a state-changing request of this session must present.
    csrf_token: str = field(repr=False)
    # Start of the user's last complete access sync (None = not yet).
    access_synced_at: datetime | None = None


class SessionService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        idle: timedelta,
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        self._idle = idle
        self._clock = clock

    async def authenticate(self, token: str | None) -> SignedInUser | None:
        """The user this session token belongs to, or ``None``.

        A missing or malformed value costs no database query. If the
        database cannot be asked, the answer is 503, not "signed out": a
        short outage must not look like an expired session.
        """
        if token is None or not is_well_formed(token):
            return None
        now = self._clock()
        problem: str | None = None
        found = None
        try:
            async with self._sessions() as session, session.begin():
                found = await sessions.find_active_session(
                    session,
                    AUTHENTICATION,
                    session_token_hash(token),
                    now,
                    now - self._idle,
                )
                if found is not None and found.last_seen_at < now - TOUCH_INTERVAL:
                    await sessions.touch_session(
                        session,
                        AUTHENTICATION,
                        found.session_id,
                        now,
                        now - TOUCH_INTERVAL,
                    )
        except (SQLAlchemyError, OSError) as exc:
            # Only the type: a driver's message may quote connection details.
            problem = type(exc).__name__
        if problem is not None:
            log.error("session_check_unavailable", error_type=problem)
            raise ServiceUnavailableError("Sign-in state could not be checked.")
        if found is None:
            return None
        return SignedInUser(
            user_id=found.user_id,
            github_user_id=found.github_user_id,
            login=found.github_login,
            name=found.name,
            avatar_url=found.avatar_url,
            session_expires_at=found.expires_at,
            csrf_token=csrf_token_for(token),
            access_synced_at=found.access_synced_at,
        )

    async def sign_out(self, token: str | None) -> bool:
        """End the session. True if there was a session to end.

        The stored GitHub tokens stay. They are used again at the next
        sign-in; while no browser is signed in, nobody syncs with them.
        """
        if token is None or not is_well_formed(token):
            return False
        async with self._sessions() as session, session.begin():
            user_id = await sessions.revoke_session(
                session, SIGN_OUT, session_token_hash(token), self._clock()
            )
        if user_id is None:
            return False
        log.info("user_signed_out", user_id=user_id)
        return True

    async def purge(self) -> int:
        """Delete sessions that ended more than ``KEEP_ENDED_FOR`` ago."""
        async with self._sessions() as session, session.begin():
            return await sessions.purge_ended_sessions(
                session, CLEAN_UP, self._clock() - KEEP_ENDED_FOR
            )
