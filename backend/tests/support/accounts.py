"""Helpers for the tests of users, stored tokens and sessions."""

from datetime import datetime, timedelta

from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.session_tokens import csrf_token_for, new_session_token
from app.auth.token_cipher import TokenCipher
from app.core.errors import ServiceUnavailableError
from app.github.oauth import GitHubUser, UserTokens
from app.models import User, UserCredential, UserSession
from app.services.accounts import LoginRecorder
from app.services.sessions import SignedInUser
from support.keys import DUMMY_KEY
from support.oauth import (
    DUMMY_ACCESS,
    DUMMY_REFRESH,
    GITHUB_USER_ID,
    LOGIN_NAME,
    NOW,
)

SessionFactory = async_sessionmaker[AsyncSession]

MAX_AGE = timedelta(days=7)
IDLE = timedelta(hours=24)

OTHER_GITHUB_USER_ID = 42424
OTHER_LOGIN_NAME = "second-leak-marker"


class MovingClock:
    """A clock the test moves by hand."""

    def __init__(self, start: datetime = NOW) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def github_user(
    user_id: int = GITHUB_USER_ID,
    login: str = LOGIN_NAME,
    name: str | None = "Octo Cat",
    avatar_url: str | None = "https://avatars.githubusercontent.com/u/31337?v=4",
) -> GitHubUser:
    return GitHubUser(id=user_id, login=login, name=name, avatar_url=avatar_url)


def user_tokens(
    access: str = DUMMY_ACCESS,
    refresh: str | None = DUMMY_REFRESH,
    now: datetime = NOW,
) -> UserTokens:
    return UserTokens(
        access_token=SecretStr(access),
        expires_at=now + timedelta(hours=8),
        refresh_token=None if refresh is None else SecretStr(refresh),
        refresh_token_expires_at=(
            None if refresh is None else now + timedelta(days=184)
        ),
    )


def cipher(*keys: str) -> TokenCipher:
    return TokenCipher(list(keys) or [DUMMY_KEY])


def recorder(
    factory: SessionFactory,
    clock: MovingClock | None = None,
    *,
    keys: tuple[str, ...] = (DUMMY_KEY,),
    max_sessions: int = 10,
    admins: frozenset[int] = frozenset(),
) -> LoginRecorder:
    return LoginRecorder(
        factory,
        cipher(*keys),
        max_age=MAX_AGE,
        max_sessions=max_sessions,
        admin_github_ids=admins,
        clock=clock or MovingClock(),
    )


async def all_users(factory: SessionFactory) -> list[User]:
    async with factory() as session:
        return list((await session.execute(select(User).order_by(User.id))).scalars())


async def all_credentials(factory: SessionFactory) -> list[UserCredential]:
    async with factory() as session:
        rows = await session.execute(
            select(UserCredential).order_by(UserCredential.user_id)
        )
        return list(rows.scalars())


async def all_sessions(factory: SessionFactory) -> list[UserSession]:
    async with factory() as session:
        rows = await session.execute(select(UserSession).order_by(UserSession.id))
        return list(rows.scalars())


async def active_sessions(factory: SessionFactory) -> list[UserSession]:
    return [row for row in await all_sessions(factory) if row.revoked_at is None]


async def database_dump(factory: SessionFactory) -> str:
    """Every value of the three tables as text: what somebody with a copy
    of the database could read."""
    parts: list[str] = []
    async with factory() as session:
        for table in ("users", "user_credentials", "sessions"):
            rows = await session.execute(text(f"SELECT * FROM {table}"))  # noqa: S608
            for row in rows:
                for value in row:
                    if isinstance(value, bytes | memoryview):
                        raw = bytes(value)
                        parts.append(raw.hex())
                        parts.append(raw.decode("latin-1"))
                    else:
                        parts.append(str(value))
    return "\n".join(parts)


class MemorySessions:
    """Stands in for ``SessionService`` in the tests of the HTTP layer.

    Sessions live in a dict. The CSRF token is the real derivation, so the
    real check in ``app.api.deps`` runs against it.
    """

    def __init__(self) -> None:
        self.users: dict[str, SignedInUser] = {}
        self.asked: list[str | None] = []
        self.signed_out: list[str | None] = []
        self.unavailable = False

    def add(
        self,
        token: str | None = None,
        *,
        user_id: int = 7,
        github_user_id: int = GITHUB_USER_ID,
        login: str = LOGIN_NAME,
    ) -> str:
        token = token or new_session_token()
        self.users[token] = SignedInUser(
            user_id=user_id,
            github_user_id=github_user_id,
            login=login,
            name="Octo Cat",
            avatar_url="https://avatars.githubusercontent.com/u/31337?v=4",
            session_expires_at=NOW + MAX_AGE,
            csrf_token=csrf_token_for(token),
        )
        return token

    async def authenticate(self, token: str | None) -> SignedInUser | None:
        self.asked.append(token)
        if self.unavailable:
            raise ServiceUnavailableError()
        return self.users.get(token or "")

    async def sign_out(self, token: str | None) -> bool:
        self.signed_out.append(token)
        return self.users.pop(token or "", None) is not None
