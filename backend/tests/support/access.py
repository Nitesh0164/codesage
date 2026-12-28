"""Helpers for the tests of the access sync, token refresh and revocation.

GitHub is never contacted. Two stand-ins replace the two clients:

- ``StubGitHub`` answers the two listings from a dict the test fills in.
- ``StubOAuth`` answers the token refresh and counts how often it is asked.

Both can run a hook in the middle of a call, which is how the tests make
something else happen "while GitHub is being asked".
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from pydantic import SecretStr
from sqlalchemy import select, text

from app.github.errors import GitHubAppError, UserRequestRefusedError
from app.github.oauth import UserTokens
from app.github.user_api import (
    RepositoryPermissions,
    RequestBudget,
    UserInstallation,
    UserRepository,
)
from app.models import RepoAccess, Repository, User
from app.repositories import repo_access
from app.repositories.context import SystemContext
from app.repositories.repo_access import EffectiveAccess
from app.services.access_sync import AccessSyncService
from app.services.credentials import TokenVault
from app.services.user_tokens import UserTokenService
from support.accounts import (
    IDLE,
    MovingClock,
    SessionFactory,
    cipher,
    github_user,
    recorder,
    user_tokens,
)
from support.installations import (
    INSTALLATION_ID,
    RecordingTokenCache,
    TransactionalSync,
    at,
    envelope,
    installation_payload,
)
from support.keys import DUMMY_KEY
from support.oauth import GITHUB_USER_ID, LOGIN_NAME

INTERVAL = timedelta(minutes=15)
MAX_AGE = timedelta(minutes=45)

TEST = SystemContext("access_tests")

# The flags GitHub sets for each role: a role includes every weaker one.
_FLAGS = ("pull", "triage", "push", "maintain", "admin")
_ROLE_TOP_FLAG = {
    "read": "pull",
    "triage": "triage",
    "write": "push",
    "maintain": "maintain",
    "admin": "admin",
}

Hook = Callable[[], Awaitable[None]]


def flags_for(permission: str) -> dict[str, bool]:
    top = _FLAGS.index(_ROLE_TOP_FLAG[permission])
    return {flag: index <= top for index, flag in enumerate(_FLAGS)}


class StubGitHub:
    """Stands in for ``GitHubUserClient``.

    ``installations`` maps a GitHub installation id to its repositories:
    ``{repository id: permission}``. A permission of ``None`` is a
    repository listed without any permission flag.
    """

    def __init__(self) -> None:
        self.installations: dict[int, dict[int, str | None]] = {}
        self.suspended: set[int] = set()
        # Raised instead of an answer: by the installations listing, or by
        # the repository listing of one installation.
        self.fail: GitHubAppError | None = None
        self.fail_installation: dict[int, GitHubAppError] = {}
        # Awaited after the installations were listed, i.e. in the middle.
        self.midway: Hook | None = None
        self.tokens_seen: list[str] = []
        self.requests = 0
        # --- The question about ONE repository (the live admin check) ---
        # Raised instead of an answer, one per question, first in first
        # out. When the list is empty the stand-in answers again.
        self.fail_find: list[GitHubAppError] = []
        # Awaited after GitHub "answered" and before the caller gets the
        # answer: something happens while GitHub is being asked.
        self.during_find: Hook | None = None
        self.finds = 0

    def grant(self, installation_id: int, **repositories: str | None) -> "StubGitHub":
        """``grant(4242, r701="admin")``: keyword names are ``r<id>``."""
        self.installations.setdefault(installation_id, {}).update(
            {int(name[1:]): permission for name, permission in repositories.items()}
        )
        return self

    async def list_installations(
        self, access_token: SecretStr, budget: RequestBudget
    ) -> list[UserInstallation]:
        budget.spend()
        self.requests += 1
        self.tokens_seen.append(access_token.get_secret_value())
        if self.fail is not None:
            raise self.fail
        found = [
            UserInstallation(
                id=installation_id,
                suspended_at=at(0) if installation_id in self.suspended else None,
            )
            for installation_id in self.installations
        ]
        if self.midway is not None:
            hook, self.midway = self.midway, None
            await hook()
        return found

    async def list_installation_repositories(
        self, access_token: SecretStr, installation_id: int, budget: RequestBudget
    ) -> list[UserRepository]:
        budget.spend()
        self.requests += 1
        if installation_id in self.fail_installation:
            raise self.fail_installation[installation_id]
        return [
            UserRepository(
                id=repository_id,
                permissions=(
                    None
                    if permission is None
                    else RepositoryPermissions(**flags_for(permission))
                ),
            )
            for repository_id, permission in self.installations[installation_id].items()
        ]

    async def find_installation_repository(
        self,
        access_token: SecretStr,
        installation_id: int,
        repository_id: int,
        budget: RequestBudget,
    ) -> UserRepository | None:
        budget.spend()
        self.requests += 1
        self.finds += 1
        self.tokens_seen.append(access_token.get_secret_value())
        if self.fail_find:
            raise self.fail_find.pop(0)
        if installation_id in self.fail_installation:
            raise self.fail_installation[installation_id]
        listed = self.installations.get(installation_id)
        if self.during_find is not None:
            hook, self.during_find = self.during_find, None
            await hook()
        if listed is None:
            # GitHub: this user cannot reach that installation.
            raise UserRequestRefusedError(404)
        if repository_id not in listed:
            return None
        permission = listed[repository_id]
        return UserRepository(
            id=repository_id,
            permissions=(
                None
                if permission is None
                else RepositoryPermissions(**flags_for(permission))
            ),
        )


class StubOAuth:
    """Stands in for ``GitHubOAuthClient.refresh_tokens``.

    Like GitHub, it accepts each refresh token ONCE: a second request with
    the same token is recorded in ``reused`` (and would be an error).
    """

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.reused: list[str] = []
        self.fail: GitHubAppError | None = None
        # Awaited while "GitHub is answering".
        self.during: Hook | None = None
        self.issued = 0

    async def refresh_tokens(
        self, *, refresh_token: SecretStr, now: datetime
    ) -> UserTokens:
        value = refresh_token.get_secret_value()
        if value in self.calls:
            self.reused.append(value)
        self.calls.append(value)
        if self.during is not None:
            await self.during()
        if self.fail is not None:
            raise self.fail
        self.issued += 1
        return UserTokens(
            access_token=SecretStr(f"dummy-test-only-new-access-{self.issued:04d}"),
            expires_at=now + timedelta(hours=8),
            refresh_token=SecretStr(f"dummy-test-only-new-refresh-{self.issued:04d}"),
            refresh_token_expires_at=now + timedelta(days=184),
        )


def vault(*keys: str) -> TokenVault:
    return TokenVault(cipher(*(keys or (DUMMY_KEY,))))


def token_service(
    factory: SessionFactory, oauth: StubOAuth, clock: MovingClock
) -> UserTokenService:
    return UserTokenService(factory, vault(), oauth, clock)  # type: ignore[arg-type]


def sync_service(
    factory: SessionFactory,
    github: StubGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
    **limits: Any,
) -> AccessSyncService:
    return AccessSyncService(
        factory,
        token_service(factory, oauth, clock),
        github,  # type: ignore[arg-type]
        interval=INTERVAL,
        max_age=MAX_AGE,
        session_idle=IDLE,
        clock=clock,
        **limits,
    )


async def sign_in(
    factory: SessionFactory,
    clock: MovingClock,
    github_user_id: int = GITHUB_USER_ID,
    *,
    login: str = LOGIN_NAME,
    access: str | None = None,
    refresh: str | None = "default",
) -> int:
    """Sign a user in the real way (``LoginRecorder``). Returns our user id."""
    tokens = user_tokens(
        access=access or f"dummy-test-only-access-of-{github_user_id}",
        refresh=(
            f"dummy-test-only-refresh-of-{github_user_id}"
            if refresh == "default"
            else refresh
        ),
        now=clock.now,
    )
    await recorder(factory, clock)(
        github_user(user_id=github_user_id, login=login), tokens, None
    )
    async with factory() as session:
        return int(
            (
                await session.execute(
                    select(User.id).where(User.github_user_id == github_user_id)
                )
            ).scalar_one()
        )


def installer(factory: SessionFactory, clock: MovingClock) -> TransactionalSync:
    return TransactionalSync(factory, RecordingTokenCache(), clock=clock)


async def install(
    factory: SessionFactory,
    clock: MovingClock,
    *repositories: int,
    installation_id: int = INSTALLATION_ID,
    minute: float = 0,
) -> None:
    """Record an installation with repositories, through the real handler."""
    await installer(factory, clock).on_installation(
        envelope(
            "installation", "created", at(minute), installation_id=installation_id
        ),
        installation_payload(
            "created", at(minute), repositories, installation_id=installation_id
        ),
    )


async def access_rows(factory: SessionFactory) -> dict[tuple[int, int], str]:
    """Every row of repo_access: {(user id, GitHub repository id): permission}."""
    async with factory() as session:
        rows = await session.execute(
            select(
                RepoAccess.user_id,
                Repository.github_repository_id,
                RepoAccess.permission,
            ).join(Repository, Repository.id == RepoAccess.repository_id)
        )
        return {(r.user_id, r.github_repository_id): r.permission for r in rows}


async def visible(
    factory: SessionFactory, user_id: int, now: datetime
) -> dict[int, str]:
    """What the user may see at ``now``: {GitHub repository id: permission}."""
    async with factory() as session:
        found: list[EffectiveAccess] = await repo_access.effective_access(
            session, TEST, user_id, now - MAX_AGE
        )
    return {item.github_repository_id: item.permission for item in found}


async def user_row(factory: SessionFactory, user_id: int) -> User:
    async with factory() as session:
        return (
            await session.execute(select(User).where(User.id == user_id))
        ).scalar_one()


async def set_access_expiry(
    factory: SessionFactory, user_id: int, at_: datetime | None
) -> None:
    """Set when the stored access token expires (the time is not secret)."""
    async with factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE user_credentials SET access_token_expires_at = :at "
                "WHERE user_id = :id"
            ),
            {"at": at_, "id": user_id},
        )


async def both(*awaitables: Awaitable[Any]) -> list[Any]:
    """Run at the same time; exceptions are returned, not raised."""
    return list(await asyncio.gather(*awaitables, return_exceptions=True))
