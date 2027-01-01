"""Helpers for the tests of repository access checks and admin routes.

``Tenants`` builds a small world in the test database, through the real
code paths: users sign in (``LoginRecorder``), installations arrive as
events (``InstallationSyncService``) and access rows are written by the
real access sync, with a stand-in for GitHub.

The usual world (``two_tenants``):

    installation 4242: repositories 701, 702     installation 5151: 703
    ALICE: 701 admin, 702 read                   BOB: 703 write

Neither may see anything of the other.
"""

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy import select, text

from app.auth.session_tokens import csrf_token_for, new_session_token
from app.core.consent_text import LATEST_VERSION
from app.models import Repository
from app.services.access_sync import AccessSyncOutcome
from app.services.admin import AdminService
from app.services.admin_check import LiveAdminVerifier
from app.services.consents import ConsentService, RepositoryConsentService
from app.services.repo_authz import RepoAuthorizer
from app.services.repositories import RepositoryService
from app.services.rerun import RerunService
from app.services.review_quota import QuotaDefaults
from app.services.run_views import RunViewService
from app.services.sessions import SignedInUser
from app.services.usage_views import UsageViewService
from support.access import (
    MAX_AGE,
    StubGitHub,
    StubOAuth,
    install,
    installer,
    sign_in,
    sync_service,
)
from support.accounts import MemorySessions, MovingClock, SessionFactory
from support.consent import RoutedGitHub, verifier
from support.installations import (
    INSTALLATION_ID,
    OTHER_INSTALLATION_ID,
    REPO_A,
    REPO_B,
    REPO_C,
    TransactionalSync,
)
from support.oauth import BASE_URL
from support.webhooks import FakeJobQueue

ALICE_GITHUB_ID = 31337
BOB_GITHUB_ID = 42424
ALICE_LOGIN = "alice-login-marker"
BOB_LOGIN = "bob-login-marker"

# An id no row has.
NO_SUCH_ID = 987_654_321


def no_admins() -> AdminService:
    """An admin service for apps under test that have no administrator.

    It is never asked to write: without an admin nothing is recorded.
    """
    return AdminService(None, admin_github_ids=frozenset())  # type: ignore[arg-type]


def signed_in(user_id: int, github_user_id: int, login: str) -> SignedInUser:
    """What the session layer hands to a route for this user."""
    token = new_session_token()
    return SignedInUser(
        user_id=user_id,
        github_user_id=github_user_id,
        login=login,
        name=None,
        avatar_url=None,
        session_expires_at=MovingClock().now + timedelta(days=7),
        csrf_token=csrf_token_for(token),
    )


@dataclass
class Tenants:
    factory: SessionFactory
    clock: MovingClock = field(default_factory=MovingClock)
    github: dict[int, StubGitHub] = field(default_factory=dict)
    # The access token each user signed in with -> their user id.
    token_owners: dict[str, int] = field(default_factory=dict)
    # Answers the token refresh of the live admin check.
    oauth: StubOAuth = field(default_factory=StubOAuth)

    async def user(self, github_user_id: int, login: str) -> SignedInUser:
        user_id = await sign_in(self.factory, self.clock, github_user_id, login=login)
        self.github[user_id] = StubGitHub()
        self.token_owners[f"dummy-test-only-access-of-{github_user_id}"] = user_id
        return signed_in(user_id, github_user_id, login)

    def live_github(self) -> RoutedGitHub:
        """GitHub as the live admin check sees it: each user's question is
        answered by the same stand-in their syncs use."""

        def owner_of(token: str) -> StubGitHub | None:
            user_id = self.token_owners.get(token)
            return None if user_id is None else self.github[user_id]

        return RoutedGitHub(owner_of)

    def verifier(self, **limits: Any) -> LiveAdminVerifier:
        return verifier(
            self.factory, self.live_github(), self.oauth, self.clock, **limits
        )

    def consent(
        self, *, version: str = LATEST_VERSION, **limits: Any
    ) -> RepositoryConsentService:
        """The real consent service, on the test's clock and stand-ins."""
        return RepositoryConsentService(
            self.factory,
            texts=ConsentService(text_version=version),
            max_age=MAX_AGE,
            verifier=self.verifier(**limits),
            clock=self.clock,
        )

    async def install(self, installation_id: int, *repositories: int) -> None:
        await install(
            self.factory, self.clock, *repositories, installation_id=installation_id
        )

    async def try_sync(self, user: SignedInUser, **grants: Any) -> AccessSyncOutcome:
        """Run the real access sync. ``try_sync(alice, i4242={701: "admin"})``
        REPLACES what GitHub says about this user."""
        github = self.github[user.user_id]
        github.installations = {
            int(name[1:]): dict(repositories) for name, repositories in grants.items()
        }
        return await sync_service(
            self.factory, github, StubOAuth(), self.clock
        ).sync_user(user.user_id)

    async def sync(self, user: SignedInUser, **grants: Any) -> None:
        """``try_sync`` that must succeed."""
        outcome = await self.try_sync(user, **grants)
        assert outcome is AccessSyncOutcome.SYNCED, outcome

    async def repo_id(self, github_repository_id: int) -> int:
        """CodeSage's own id of a repository (what the API takes)."""
        async with self.factory() as session:
            found = await session.execute(
                select(Repository.id).where(
                    Repository.github_repository_id == github_repository_id
                )
            )
            return int(found.scalar_one())

    def events(self) -> TransactionalSync:
        """The installation webhook handlers, each event in one transaction."""
        return installer(self.factory, self.clock)

    def repositories(self) -> RepositoryService:
        return RepositoryService(
            self.factory, max_age=MAX_AGE, text_version="v1", clock=self.clock
        )

    def authorizer(self) -> RepoAuthorizer:
        return RepoAuthorizer(max_age=MAX_AGE, clock=self.clock)

    def admins(self, *github_user_ids: int) -> AdminService:
        return AdminService(
            self.factory,
            admin_github_ids=frozenset(github_user_ids),
            text_version="v1",
            clock=self.clock,
        )

    async def execute(self, statement: str, **values: Any) -> None:
        """Change the database directly, past every handler. For building a
        state the handlers would never leave behind."""
        async with self.factory() as session, session.begin():
            await session.execute(text(statement), values)


@dataclass
class TwoTenants:
    world: Tenants
    alice: SignedInUser
    bob: SignedInUser
    # CodeSage's ids of the repositories 701, 702 (alice) and 703 (bob).
    repo_a: int
    repo_b: int
    repo_c: int


async def two_tenants(factory: SessionFactory) -> TwoTenants:
    world = Tenants(factory)
    await world.install(INSTALLATION_ID, REPO_A, REPO_B)
    await world.install(OTHER_INSTALLATION_ID, REPO_C)
    alice = await world.user(ALICE_GITHUB_ID, ALICE_LOGIN)
    bob = await world.user(BOB_GITHUB_ID, BOB_LOGIN)
    await world.sync(alice, i4242={REPO_A: "admin", REPO_B: "read"})
    await world.sync(bob, i5151={REPO_C: "write"})
    return TwoTenants(
        world=world,
        alice=alice,
        bob=bob,
        repo_a=await world.repo_id(REPO_A),
        repo_b=await world.repo_id(REPO_B),
        repo_c=await world.repo_id(REPO_C),
    )


# --- The HTTP layer ------------------------------------------------------------

COOKIE = "codesage_session"
CSRF = "X-CSRF-Token"


@dataclass
class Api:
    """The real app, with the real services on the test database. Only the
    session lookup is a stand-in, so a test can say who is signed in."""

    app: FastAPI
    sessions: MemorySessions
    tokens: dict[int, str] = field(default_factory=dict)

    def browser(self, user: SignedInUser | None = None) -> httpx.AsyncClient:
        """A browser signed in as ``user`` (``None`` = not signed in)."""
        cookies = {}
        if user is not None:
            token = self.sessions.add(
                user_id=user.user_id,
                github_user_id=user.github_user_id,
                login=user.login,
            )
            self.tokens[user.user_id] = token
            cookies[COOKIE] = token
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url=BASE_URL,
            cookies=cookies,
        )

    def csrf(self, user: SignedInUser) -> dict[str, str]:
        """The header a changing request of this user's browser carries."""
        return {CSRF: csrf_token_for(self.tokens[user.user_id])}


def build_api(app: FastAPI, world: Tenants, *admin_github_ids: int) -> Api:
    sessions = MemorySessions()
    app.state.session_service = sessions
    app.state.repository_service = world.repositories()
    app.state.run_view_service = RunViewService(
        world.factory, max_age=MAX_AGE, clock=world.clock
    )
    jobs = FakeJobQueue()
    app.state.job_queue = jobs
    app.state.rerun_service = RerunService(
        world.factory,
        max_age=MAX_AGE,
        text_version="v1",
        quota=QuotaDefaults(50, 50),
        enqueue=jobs.enqueue_review_run,
        clock=world.clock,
    )
    app.state.usage_view_service = UsageViewService(
        world.factory,
        quota=QuotaDefaults(10, 30),
        account_month_usd=Decimal("0.5"),
        clock=world.clock,
    )
    app.state.admin_service = world.admins(*admin_github_ids)
    app.state.consent_service = ConsentService(text_version=LATEST_VERSION)
    app.state.repository_consent_service = world.consent()
    return Api(app=app, sessions=sessions)


def without_request_id(body: dict[str, Any]) -> dict[str, Any]:
    """An error answer with the one part removed that differs every time."""
    error = {k: v for k, v in body["error"].items() if k != "request_id"}
    return {**body, "error": error}
