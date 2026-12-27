"""The world of the tenant isolation suite, and the model it is checked against.

The world (built through the real code paths, in the test database):

    installation ACME:   repositories A1, A2, S (shared)
    installation GLOBEX: repositories B1, B2

    alice: A1 admin, A2 write, S admin          bob: B1 admin, B2 read, S read
    carol: signed in, synced, sees nothing      dana: administrator, sees nothing
    visitor: no session

Three parts:

1. **Names that can be searched for.** Every login, repository name,
   account name and GitHub id below occurs nowhere else. If one of them
   turns up in an answer to somebody who may not see it, that is a leak,
   found by a plain text search.
2. **The model** (``Model``): a few dictionaries that say what SHOULD be
   visible, kept by hand next to the database. Every event is applied to
   both. The model knows nothing of SQL, locks or sessions; it only knows
   the rules. Where the two disagree, one of them is wrong.
3. **The route table** (``ROUTES``): one rule for every address and method
   the app answers. A route without a rule fails the suite.

Nothing here uses the system clock or unseeded randomness: the clock is
moved by hand and the random walk takes a seed.
"""

import io
import random
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.routing import APIRoute
from pydantic import SecretStr
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.routing import Route

from app.auth.permissions import Permission
from app.auth.session_tokens import csrf_token_for
from app.github.user_api import RequestBudget, UserRepository
from app.models import Installation, Repository, User
from app.services.access_sync import AccessSyncOutcome
from app.services.admin import AdminService
from app.services.installations import SyncResult
from app.services.repo_authz import RepoAuthorizer
from app.services.repositories import RepositoryService
from app.services.sessions import SessionService, SignedInUser
from support.access import (
    MAX_AGE,
    Hook,
    StubGitHub,
    StubOAuth,
    installer,
    sync_service,
)
from support.accounts import (
    IDLE,
    MovingClock,
    SessionFactory,
    github_user,
    recorder,
    user_tokens,
)
from support.installations import TransactionalSync, envelope
from support.oauth import BASE_URL
from support.webhooks import FakeJobQueue

# --- Who and what -------------------------------------------------------------


@dataclass(frozen=True)
class Tenant:
    """One installation of the App: an account and its repositories."""

    key: str
    installation_id: int
    account_id: int
    account_login: str


@dataclass(frozen=True)
class Repo:
    key: str
    github_id: int
    name: str


@dataclass(frozen=True)
class Person:
    key: str
    github_user_id: int
    login: str
    name: str

    @property
    def avatar_url(self) -> str:
        return f"https://avatars.example.invalid/u/{self.github_user_id}"

    # DUMMY, TEST-ONLY VALUES - not secrets. They stand in for the tokens
    # GitHub would issue; nobody may ever see them in an answer or a log.
    @property
    def access_token(self) -> str:
        return f"dummy-test-only-access-of-{self.key}"

    @property
    def refresh_token(self) -> str:
        return f"dummy-test-only-refresh-of-{self.key}"


ACME = Tenant("acme", 610001, 910000001, "acme-ACCOUNT-a1f0")
GLOBEX = Tenant("globex", 620002, 920000002, "globex-ACCOUNT-b2e9")
TENANTS = {tenant.key: tenant for tenant in (ACME, GLOBEX)}

A1 = Repo("A1", 810000101, "atlas-REPO-17c4")
A2 = Repo("A2", 810000102, "anvil-REPO-28d5")
S = Repo("S", 810000103, "shared-REPO-39e6")
B1 = Repo("B1", 820000201, "birch-REPO-4af7")
B2 = Repo("B2", 820000202, "basalt-REPO-5b08")
REPOS = {repo.key: repo for repo in (A1, A2, S, B1, B2)}

ALICE = Person("alice", 710000001, "alice-LOGIN-61a2", "Alice NAME-71b3")
BOB = Person("bob", 720000002, "bob-LOGIN-62c4", "Bob NAME-72d5")
CAROL = Person("carol", 730000003, "carol-LOGIN-63e6", "Carol NAME-73f7")
DANA = Person("dana", 740000004, "dana-LOGIN-64a8", "Dana NAME-74b9")
PEOPLE = {person.key: person for person in (ALICE, BOB, CAROL, DANA)}

# Somebody without a session. Not a person: there is nothing to know.
VISITOR = "visitor"
ACTORS = (*PEOPLE, VISITOR)

ROLES = ("read", "triage", "write", "maintain", "admin")

# An id no row has.
NO_SUCH_ID = 987_654_321
MISSING = "missing"

# Every dummy token starts like this, also the ones a refresh issues.
TOKEN_PREFIX = "dummy-test-only-"  # noqa: S105

COOKIE = "codesage_session"
CSRF = "X-CSRF-Token"
REQUEST_ID = "X-Request-ID"

API = "/api/v1"
ME = f"{API}/me"
REPOS_PATH = f"{API}/repos"
ADMIN = f"{API}/admin"
ADMIN_REPOSITORIES = f"{ADMIN}/repositories"
ADMIN_AUDIT = f"{ADMIN}/audit-log"
LOGOUT = "/auth/logout"
NO_SUCH_ADDRESS = f"{API}/no-such-address"


def initial_github() -> dict[str, dict[str, dict[str, str]]]:
    """What GitHub says at the start: person -> installation -> repository -> role."""
    return {
        "alice": {"acme": {"A1": "admin", "A2": "write", "S": "admin"}},
        "bob": {"globex": {"B1": "admin", "B2": "read"}, "acme": {"S": "read"}},
        "carol": {},
        "dana": {},
    }


# --- The model ----------------------------------------------------------------


@dataclass
class Model:
    """What should be true. Plain data and the rules, nothing else.

    ``rows`` are the access rows a sync wrote: person -> repository ->
    (role, the installation the repository was listed under). ``github`` is
    what GitHub would answer if asked now; it reaches ``rows`` only through
    ``sync``.
    """

    clock: MovingClock
    admins: frozenset[str] = frozenset({"dana"})
    home: dict[str, str] = field(
        default_factory=lambda: {
            "A1": "acme",
            "A2": "acme",
            "S": "acme",
            "B1": "globex",
            "B2": "globex",
        }
    )
    removed: set[str] = field(default_factory=set)
    suspended: set[str] = field(default_factory=set)
    uninstalled: set[str] = field(default_factory=set)
    github: dict[str, dict[str, dict[str, str]]] = field(default_factory=initial_github)
    rows: dict[str, dict[str, tuple[str, str]]] = field(
        default_factory=lambda: {key: {} for key in PEOPLE}
    )
    synced_at: dict[str, datetime | None] = field(
        default_factory=lambda: dict.fromkeys(PEOPLE)
    )
    signed_in: dict[str, bool] = field(
        default_factory=lambda: dict.fromkeys(PEOPLE, False)
    )
    has_tokens: dict[str, bool] = field(
        default_factory=lambda: dict.fromkeys(PEOPLE, False)
    )

    # --- What follows from the state ---

    def active(self, tenant: str) -> bool:
        return tenant not in self.suspended and tenant not in self.uninstalled

    def fresh(self, person: str) -> bool:
        """Was this person's access confirmed recently enough to count?"""
        synced_at = self.synced_at[person]
        return synced_at is not None and synced_at > self.clock.now - MAX_AGE

    def visible(self, actor: str) -> dict[str, str]:
        """repository -> role, for everything this actor may see right now."""
        if actor not in PEOPLE or not self.fresh(actor):
            return {}
        return {
            repo: role
            for repo, (role, listed_under) in self.rows[actor].items()
            if repo not in self.removed
            and self.home[repo] == listed_under
            and self.active(listed_under)
        }

    def full_name(self, repo: str) -> str:
        return f"{TENANTS[self.home[repo]].account_login}/{REPOS[repo].name}"

    # --- Events ---

    def _installation_event(self, tenant: str) -> None:
        """Every installation event ends by deleting rows that must not
        exist: all of a suspended or uninstalled installation, otherwise
        those of its removed repositories."""
        everything = not self.active(tenant)
        for rows in self.rows.values():
            for repo in list(rows):
                at_home = self.home[repo] == tenant
                if everything:
                    doomed = at_home or rows[repo][1] == tenant
                else:
                    doomed = at_home and repo in self.removed
                if doomed:
                    del rows[repo]

    def suspend(self, tenant: str) -> None:
        if tenant not in self.uninstalled:
            self.suspended.add(tenant)
        self._installation_event(tenant)

    def unsuspend(self, tenant: str) -> None:
        if tenant not in self.uninstalled:
            self.suspended.discard(tenant)
        self._installation_event(tenant)

    def uninstall(self, tenant: str) -> None:
        # Final: nothing brings an uninstalled installation back.
        self.uninstalled.add(tenant)
        self.removed.update(r for r, home in self.home.items() if home == tenant)
        self._installation_event(tenant)

    def add(self, repo: str, tenant: str) -> None:
        """'Repository added' sent by ``tenant``: the repository is theirs now."""
        if tenant not in self.uninstalled:
            self.home[repo] = tenant
            self.removed.discard(repo)
        self._installation_event(tenant)

    def remove(self, repo: str, tenant: str) -> None:
        """'Repository removed' sent by ``tenant``. Only the installation
        that has the repository can remove it."""
        if tenant not in self.uninstalled and self.home[repo] == tenant:
            self.removed.add(repo)
        self._installation_event(tenant)

    def say(self, person: str, tenant: str, repo: str, role: str | None) -> None:
        """Change what GitHub would answer. Nothing else changes."""
        listed = self.github[person].setdefault(tenant, {})
        if role is None:
            listed.pop(repo, None)
        else:
            listed[repo] = role

    def sync(self, person: str) -> None:
        """A complete sync: the rows become what GitHub says, as far as
        CodeSage knows the repository under exactly that installation."""
        self.rows[person] = {
            repo: (role, tenant)
            for tenant, listed in self.github[person].items()
            if self.active(tenant)
            for repo, role in listed.items()
            if repo not in self.removed and self.home[repo] == tenant
        }
        self.synced_at[person] = self.clock.now

    def revoke(self, person: str) -> None:
        """The person took the App's authorization away at GitHub."""
        self.rows[person] = {}
        self.synced_at[person] = None
        self.signed_in[person] = False
        self.has_tokens[person] = False

    def sign_in(self, person: str) -> None:
        self.signed_in[person] = True
        self.has_tokens[person] = True

    def sign_out(self, person: str) -> None:
        self.signed_in[person] = False


# --- The route table ----------------------------------------------------------


class Kind(StrEnum):
    # The same for everybody; says nothing about any tenant.
    PUBLIC = "public"
    # Starts or finishes a sign-in. Knows no user yet.
    SIGN_IN = "sign_in"
    # Called by GitHub, proven by a signature. A session means nothing here.
    WEBHOOK = "webhook"
    # About the signed-in user themselves.
    SESSION = "session"
    # About ONE repository: needs ``min_permission`` there.
    REPOSITORY = "repository"
    # For administrators.
    ADMIN = "admin"


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(frozen=True)
class Rule:
    method: str
    path: str
    kind: Kind
    min_permission: Permission | None = None

    @property
    def changes(self) -> bool:
        return self.method not in SAFE_METHODS

    @property
    def label(self) -> str:
        return f"{self.method} {self.path}"


_ADMIN_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")

# Every address and method the app answers. A new route needs a line here,
# or ``test_isolation_setup`` fails: nobody adds an endpoint without saying
# who may call it.
ROUTES: tuple[Rule, ...] = (
    Rule("GET", "/api/v1/health", Kind.PUBLIC),
    Rule("GET", "/api/v1/ready", Kind.PUBLIC),
    Rule("GET", "/api/openapi.json", Kind.PUBLIC),
    Rule("HEAD", "/api/openapi.json", Kind.PUBLIC),
    Rule("GET", "/api/docs", Kind.PUBLIC),
    Rule("HEAD", "/api/docs", Kind.PUBLIC),
    Rule("GET", "/docs/oauth2-redirect", Kind.PUBLIC),
    Rule("HEAD", "/docs/oauth2-redirect", Kind.PUBLIC),
    Rule("GET", "/auth/github/login", Kind.SIGN_IN),
    Rule("GET", "/auth/github/callback", Kind.SIGN_IN),
    Rule("POST", "/webhooks/github", Kind.WEBHOOK),
    Rule("POST", "/auth/logout", Kind.SESSION),
    Rule("GET", "/api/v1/me", Kind.SESSION),
    Rule("GET", "/api/v1/repos", Kind.SESSION),
    Rule("GET", "/api/v1/repos/{repo_id}", Kind.REPOSITORY, Permission.READ),
    Rule("GET", "/api/v1/admin/audit-log", Kind.ADMIN),
    Rule("GET", "/api/v1/admin/repositories", Kind.ADMIN),
    *(
        Rule(method, "/api/v1/admin/{rest:path}", Kind.ADMIN)
        for method in _ADMIN_METHODS
    ),
)


_HTTP_METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"}
)


def served_routes(app: FastAPI) -> set[tuple[str, str]]:
    """(METHOD, path) of everything ``app`` answers, hidden routes included.

    Three sources, because no single one is complete:

    - the API description (``openapi()``): the full path of every visible
      route, whatever way the framework stores included routers;
    - the route modules: routes that are hidden from the description. Their
      prefix is taken from a visible route of the same router;
    - ``app.routes``: plain routes the framework adds itself (the docs).
    """
    described = app.openapi()["paths"]
    found = {
        (key.upper(), path)
        for path, item in described.items()
        for key in item
        if key.upper() in _HTTP_METHODS
    }
    for route in app.routes:
        # A route of its own (an API route is one too): the path is complete.
        if isinstance(route, Route):
            found.update((method, route.path) for method in route.methods or ())
        else:
            found.update(_hidden_routes(route, set(described)))
    return found


def _hidden_routes(included: Any, described: set[str]) -> set[tuple[str, str]]:
    """The routes of one included router that the description leaves out."""
    router = getattr(included, "original_router", None)
    if router is None:
        raise AssertionError(f"a kind of route this suite cannot read: {included!r}")
    routes = [route for route in router.routes if isinstance(route, APIRoute)]
    if len(routes) != len(router.routes):
        raise AssertionError("a router holds something that is not an API route")
    hidden = [route for route in routes if not route.include_in_schema]
    if not hidden:
        return set()
    prefixes = {
        path.removesuffix(route.path)
        for route in routes
        if route.include_in_schema
        for path in described
        if path.endswith(route.path)
    }
    if len(prefixes) != 1:
        raise AssertionError("cannot tell under which prefix a hidden route is served")
    prefix = prefixes.pop()
    return {
        (method, prefix + route.path)
        for route in hidden
        for method in route.methods or ()
    }


def unclassified(app: FastAPI) -> set[tuple[str, str]]:
    """Routes the app serves that have no rule."""
    return served_routes(app) - {(rule.method, rule.path) for rule in ROUTES}


def orphaned(app: FastAPI) -> set[tuple[str, str]]:
    """Rules for routes the app does not serve."""
    return {(rule.method, rule.path) for rule in ROUTES} - served_routes(app)


# --- The world ----------------------------------------------------------------


class _Pong:
    """Stands in for Redis where only ``/ready`` would ask it."""

    def ping(self) -> bool:
        return True


@dataclass
class Statement:
    sql: str
    parameters: tuple[Any, ...]


Event = tuple[Any, ...]


class InterruptibleGitHub(StubGitHub):
    """The stand-in GitHub, with one more place where something can happen.

    ``meanwhile`` is awaited once, after the first installation's
    repositories were listed: the sync has asked its own database which
    installations are active and has not written anything yet. An event
    that arrives exactly then is the race the write step has to survive.
    """

    def __init__(self) -> None:
        super().__init__()
        self.meanwhile: Hook | None = None

    async def list_installation_repositories(
        self, access_token: SecretStr, installation_id: int, budget: RequestBudget
    ) -> list[UserRepository]:
        found = await super().list_installation_repositories(
            access_token, installation_id, budget
        )
        if self.meanwhile is not None:
            hook, self.meanwhile = self.meanwhile, None
            await hook()
        return found


@dataclass
class World:
    factory: SessionFactory
    app: FastAPI
    clock: MovingClock
    model: Model
    client: httpx.AsyncClient
    engine: AsyncEngine | None = None
    # person -> the session cookie of their browser.
    tokens: dict[str, str] = field(default_factory=dict)
    # Every token a person ever had, also ended ones.
    old_tokens: dict[str, list[str]] = field(
        default_factory=lambda: {key: [] for key in PEOPLE}
    )
    user_ids: dict[str, int] = field(default_factory=dict)
    repo_ids: dict[str, int] = field(default_factory=dict)
    installation_ids: dict[str, int] = field(default_factory=dict)
    stubs: dict[str, "InterruptibleGitHub"] = field(default_factory=dict)
    requests: int = 0
    # Which actor sent the request with this id (for reading the log).
    senders: dict[str, str] = field(default_factory=dict)
    # Everything the app logged since the world was built, as JSON lines.
    log: io.StringIO = field(default_factory=io.StringIO)

    # --- Building blocks ---

    def _tick(self) -> None:
        # Every event gets its own moment: no two share a clock value, so
        # none is "not newer" than the one before.
        self.clock.advance(seconds=1)

    def events(self) -> TransactionalSync:
        return installer(self.factory, self.clock)

    def _installation(self, tenant: Tenant) -> dict[str, Any]:
        return {
            "id": tenant.installation_id,
            "account": {
                "id": tenant.account_id,
                "login": tenant.account_login,
                "type": "Organization",
            },
            "repository_selection": "selected",
            "updated_at": self.clock.now.isoformat(),
            "suspended_at": (
                self.clock.now.isoformat()
                if tenant.key in self.model.suspended
                else None
            ),
            "permissions": {"contents": "read"},
        }

    @staticmethod
    def _repository(repo: Repo, tenant: Tenant) -> dict[str, Any]:
        return {
            "id": repo.github_id,
            "full_name": f"{tenant.account_login}/{repo.name}",
            "private": True,
        }

    async def _installation_event(
        self, action: str, tenant: Tenant, *repos: Repo
    ) -> SyncResult:
        return await self.events().on_installation(
            envelope(
                "installation",
                action,
                self.clock.now,
                installation_id=tenant.installation_id,
            ),
            {
                "action": action,
                "installation": self._installation(tenant),
                "repositories": [self._repository(repo, tenant) for repo in repos],
            },
        )

    async def _repositories_event(
        self, action: str, tenant: Tenant, repo: Repo
    ) -> SyncResult:
        changed = [self._repository(repo, tenant)]
        return await self.events().on_installation_repositories(
            envelope(
                "installation_repositories",
                action,
                self.clock.now,
                installation_id=tenant.installation_id,
            ),
            {
                "action": action,
                "installation": self._installation(tenant),
                "repositories_added": changed if action == "added" else [],
                "repositories_removed": changed if action == "removed" else [],
            },
        )

    # --- Events: each one changes the database AND the model ---

    async def install(self, tenant: Tenant, *repos: Repo) -> None:
        self._tick()
        await self._installation_event("created", tenant, *repos)

    async def suspend(self, tenant: str) -> None:
        self._tick()
        self.model.suspend(tenant)
        await self._installation_event("suspend", TENANTS[tenant])

    async def unsuspend(self, tenant: str) -> None:
        self._tick()
        self.model.unsuspend(tenant)
        await self._installation_event("unsuspend", TENANTS[tenant])

    async def uninstall(self, tenant: str) -> None:
        self._tick()
        self.model.uninstall(tenant)
        await self._installation_event("deleted", TENANTS[tenant])

    async def add(self, repo: str, tenant: str) -> None:
        self._tick()
        self.model.add(repo, tenant)
        await self._repositories_event("added", TENANTS[tenant], REPOS[repo])

    async def remove(self, repo: str, tenant: str) -> None:
        self._tick()
        self.model.remove(repo, tenant)
        await self._repositories_event("removed", TENANTS[tenant], REPOS[repo])

    async def move(self, repo: str, tenant: str) -> None:
        """A transfer, as GitHub reports it: removed there, added here."""
        await self.remove(repo, self.model.home[repo])
        await self.add(repo, tenant)

    def say(self, person: str, tenant: str, repo: str, role: str | None) -> None:
        self.model.say(person, tenant, repo, role)

    async def try_sync(
        self, person: str, *, github_knows_suspensions: bool = True
    ) -> AccessSyncOutcome:
        """Run the real access sync for this person, against a stand-in
        GitHub that answers what the model's ``github`` says.

        ``github_knows_suspensions=False``: GitHub's answer lists a
        suspended installation as if nothing were wrong (an answer from
        before the suspension). CodeSage's own record must still win.
        """
        self._tick()
        stub = self.stubs.setdefault(person, InterruptibleGitHub())
        stub.installations = {
            TENANTS[tenant].installation_id: {
                REPOS[repo].github_id: role for repo, role in listed.items()
            }
            for tenant, listed in self.model.github[person].items()
        }
        stub.suspended = (
            {TENANTS[t].installation_id for t in self.model.suspended}
            if github_knows_suspensions
            else set()
        )
        return await sync_service(
            self.factory, stub, StubOAuth(), self.clock
        ).sync_user(self.user_ids[person])

    def meanwhile(self, person: str, hook: Hook) -> None:
        """Let ``hook`` happen in the middle of this person's next sync:
        after GitHub was asked, before anything is written."""
        self.stubs.setdefault(person, InterruptibleGitHub()).meanwhile = hook

    async def sync(self, person: str, *, github_knows_suspensions: bool = True) -> None:
        outcome = await self.try_sync(
            person, github_knows_suspensions=github_knows_suspensions
        )
        assert outcome is AccessSyncOutcome.SYNCED, (person, outcome)
        self.model.sync(person)

    async def sign_in(self, person: str) -> str:
        """Sign in the real way (the database half of the callback)."""
        self._tick()
        who = PEOPLE[person]
        created = await recorder(self.factory, self.clock)(
            github_user(
                user_id=who.github_user_id,
                login=who.login,
                name=who.name,
                avatar_url=who.avatar_url,
            ),
            user_tokens(
                access=who.access_token, refresh=who.refresh_token, now=self.clock.now
            ),
            None,
        )
        self.tokens[person] = created.token
        self.old_tokens[person].append(created.token)
        self.model.sign_in(person)
        if person not in self.user_ids:
            async with self.factory() as session:
                found = await session.execute(
                    select(User.id).where(User.github_user_id == who.github_user_id)
                )
                self.user_ids[person] = int(found.scalar_one())
        return created.token

    async def sign_out(self, person: str) -> httpx.Response:
        """Through the real route, with the browser's own CSRF token."""
        answer = await self.call(
            person, "POST", LOGOUT, headers={CSRF: self.csrf(person)}
        )
        self.model.sign_out(person)
        return answer

    async def revoke(self, person: str) -> SyncResult:
        self._tick()
        self.model.revoke(person)
        return await self.events().on_authorization(
            envelope("github_app_authorization", "revoked", self.clock.now),
            {
                "action": "revoked",
                "sender": {
                    "id": PEOPLE[person].github_user_id,
                    "login": PEOPLE[person].login,
                },
            },
        )

    def wait(self, minutes: float) -> None:
        self.clock.advance(minutes=minutes)

    # --- Asking the API ---

    def csrf(self, person: str) -> str:
        return csrf_token_for(self.tokens[person])

    def cookie(self, actor: str) -> dict[str, str]:
        """The Cookie header of this actor's browser (none for a visitor)."""
        token = self.tokens.get(actor)
        return {} if token is None else {"Cookie": f"{COOKIE}={token}"}

    async def call(
        self,
        actor: str,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """One request from this actor's browser.

        Each request carries its own id, so its log lines can be matched to
        the actor that sent it.
        """
        self.requests += 1
        request_id = f"iso-{actor}-{self.requests:06d}"
        self.senders[request_id] = actor
        # Nothing an earlier answer set may travel with this request.
        self.client.cookies.clear()
        return await self.client.request(
            method,
            path,
            headers={REQUEST_ID: request_id, **self.cookie(actor), **(headers or {})},
            **kwargs,
        )

    def repo_path(self, repo: str) -> str:
        """The address of a repository (``MISSING`` = an id nobody has)."""
        number = NO_SUCH_ID if repo == MISSING else self.repo_ids[repo]
        return f"{REPOS_PATH}/{number}"

    def signed_in_user(self, person: str) -> SignedInUser:
        """What the session layer hands to a route for this person."""
        who = PEOPLE[person]
        return SignedInUser(
            user_id=self.user_ids[person],
            github_user_id=who.github_user_id,
            login=who.login,
            name=who.name,
            avatar_url=who.avatar_url,
            session_expires_at=self.clock.now,
            csrf_token=self.csrf(person),
        )

    def authorizer(self) -> RepoAuthorizer:
        return RepoAuthorizer(max_age=MAX_AGE, clock=self.clock)

    # --- What the model expects of the answers ---

    def item(self, actor: str, repo: str) -> dict[str, Any]:
        """One repository as this actor should be shown it."""
        return {
            "id": self.repo_ids[repo],
            "github_repository_id": REPOS[repo].github_id,
            "full_name": self.model.full_name(repo),
            "private": True,
            "permission": self.model.visible(actor)[repo],
            "reviews_enabled": False,
        }

    def listing(self, actor: str) -> list[dict[str, Any]]:
        visible = self.model.visible(actor)
        return sorted(
            (self.item(actor, repo) for repo in visible), key=lambda item: item["id"]
        )

    def admin_listing(self) -> list[dict[str, Any]]:
        model = self.model
        return sorted(
            (
                {
                    "id": self.repo_ids[repo],
                    "github_repository_id": REPOS[repo].github_id,
                    "full_name": model.full_name(repo),
                    "private": True,
                    "reviews_enabled": False,
                    "sandbox_approved": False,
                    "removed": repo in model.removed,
                    "installation_id": self.installation_ids[model.home[repo]],
                    "account_login": TENANTS[model.home[repo]].account_login,
                    "installation_suspended": model.home[repo] in model.suspended,
                    "installation_uninstalled": model.home[repo] in model.uninstalled,
                }
                for repo in REPOS
            ),
            key=lambda item: item["id"],
        )

    def forbidden(self, actor: str, *, as_admin: bool = False) -> dict[str, str]:
        """label -> text this actor must never be shown.

        ``as_admin``: the answer of an admin route to an administrator, who
        may see every repository and account, but still no other person and
        never a token.
        """
        secret: dict[str, str] = {"a token": TOKEN_PREFIX}
        for key, person in PEOPLE.items():
            for number, token in enumerate(self.old_tokens[key]):
                if key != actor:
                    secret[f"{key}'s session {number}"] = token
                    secret[f"{key}'s CSRF token {number}"] = csrf_token_for(token)
            if key != actor:
                secret[f"{key}'s login"] = person.login
                secret[f"{key}'s name"] = person.name
                secret[f"{key}'s GitHub id"] = str(person.github_user_id)
        if as_admin:
            return secret
        visible = self.model.visible(actor)
        for key, repo in REPOS.items():
            if key not in visible:
                secret[f"the name of {key}"] = repo.name
                secret[f"the GitHub id of {key}"] = str(repo.github_id)
        seen_accounts = {self.model.home[repo] for repo in visible}
        for key, tenant in TENANTS.items():
            if key not in seen_accounts:
                secret[f"the account of {key}"] = tenant.account_login
            secret[f"the account id of {key}"] = str(tenant.account_id)
            secret[f"the installation id of {key}"] = str(tenant.installation_id)
        return secret

    def leaks(
        self, actor: str, answer: httpx.Response, *, as_admin: bool = False
    ) -> list[str]:
        """What this answer shows the actor that it must not."""
        shown = shown_by(answer)
        return [
            label
            for label, value in self.forbidden(actor, as_admin=as_admin).items()
            if value in shown
        ]

    def names(self) -> dict[str, str]:
        """label -> every text that names a person, a repository or an
        account, and every token. What a log line or an answer that is
        about nobody must never contain."""
        found: dict[str, str] = {"a token": TOKEN_PREFIX}
        for key, person in PEOPLE.items():
            found[f"{key}'s login"] = person.login
            found[f"{key}'s name"] = person.name
            for number, token in enumerate(self.old_tokens[key]):
                found[f"{key}'s session {number}"] = token
                found[f"{key}'s CSRF token {number}"] = csrf_token_for(token)
        for key, repo in REPOS.items():
            found[f"the name of {key}"] = repo.name
        for key, tenant in TENANTS.items():
            found[f"the account of {key}"] = tenant.account_login
        return found

    # --- The whole check ---

    async def problems(self) -> list[str]:
        """Ask every address as every actor and compare with the model.

        Returns one line per difference; an empty list means that everybody
        sees exactly what they should and nothing else.
        """
        found: list[str] = []
        for actor in ACTORS:
            found.extend(await self._problems_of(actor))
        return found

    async def _problems_of(self, actor: str) -> list[str]:
        model = self.model
        found: list[str] = []
        signed_in = actor in PEOPLE and model.signed_in[actor]
        is_admin = signed_in and actor in model.admins

        def note(what: str, answer: httpx.Response, *, as_admin: bool = False) -> None:
            for label in self.leaks(actor, answer, as_admin=as_admin):
                found.append(f"{actor} {what}: the answer shows {label}")

        def differs(what: str, got: object, expected: object) -> None:
            if got != expected:
                found.append(f"{actor} {what}: expected {expected!r}, got {got!r}")

        # --- Who am I? ---
        me = await self.call(actor, "GET", ME)
        note("GET /me", me)
        if signed_in:
            differs("GET /me", me.status_code, 200)
            if me.status_code == 200:
                body = me.json()
                person = PEOPLE[actor]
                differs("/me user id", body["user"]["id"], self.user_ids[actor])
                differs(
                    "/me GitHub id",
                    body["user"]["github_user_id"],
                    person.github_user_id,
                )
                differs("/me login", body["user"]["login"], person.login)
                differs("/me is_admin", body["is_admin"], is_admin)
                differs("/me csrf_token", body["csrf_token"], self.csrf(actor))
        else:
            differs("GET /me", me.status_code, 401)

        # --- My repositories ---
        listed = await self.call(actor, "GET", REPOS_PATH, params={"limit": 100})
        note("GET /repos", listed)
        if signed_in:
            differs("GET /repos", listed.status_code, 200)
            if listed.status_code == 200:
                body = listed.json()
                differs("GET /repos list", body["repositories"], self.listing(actor))
                differs("GET /repos fresh", body["access_is_fresh"], model.fresh(actor))
                differs("GET /repos next", body["next_after"], None)
        else:
            differs("GET /repos", listed.status_code, 401)

        # --- Each repository, and one that does not exist ---
        visible = model.visible(actor)
        nothing: httpx.Response | None = None
        # The missing one first: its answer is what every refusal is
        # compared with.
        for repo in (MISSING, *REPOS):
            answer = await self.call(actor, "GET", self.repo_path(repo))
            nothing = nothing or answer
            what = f"GET /repos/{repo}"
            note(what, answer)
            if not signed_in:
                differs(what, answer.status_code, 401)
            elif repo in visible:
                differs(what, answer.status_code, 200)
                if answer.status_code == 200:
                    differs(what, answer.json(), self.item(actor, repo))
            else:
                differs(what, answer.status_code, 404)
                # Word for word what a repository that does not exist gives.
                differs(f"{what} body", plain(answer), plain(nothing))

        # --- The admin routes ---
        unknown = await self.call(actor, "GET", NO_SUCH_ADDRESS)
        everything = await self.call(
            actor, "GET", ADMIN_REPOSITORIES, params={"limit": 100}
        )
        audit = await self.call(actor, "GET", ADMIN_AUDIT, params={"limit": 5})
        for what, answer in (
            ("GET /admin/repositories", everything),
            ("GET /admin/audit-log", audit),
        ):
            note(what, answer, as_admin=is_admin)
            if is_admin:
                differs(what, answer.status_code, 200)
            else:
                differs(what, answer.status_code, 404)
                differs(f"{what} body", plain(answer), plain(unknown))
        if is_admin and everything.status_code == 200:
            differs(
                "GET /admin/repositories list",
                everything.json()["repositories"],
                self.admin_listing(),
            )
        if is_admin and audit.status_code == 200:
            actors = {e["actor_github_user_id"] for e in audit.json()["entries"]}
            admins = {PEOPLE[key].github_user_id for key in model.admins}
            differs("audit log actors", actors - admins, set())
        return found

    # --- Watching the database ---

    @contextmanager
    def watching(self) -> Iterator[list[Statement]]:
        """Collect every SQL statement sent while the block runs."""
        if self.engine is None:
            raise AssertionError("this world was built without its engine")
        seen: list[Statement] = []

        def record(
            conn: Any, cursor: Any, statement: str, parameters: Any, *rest: Any
        ) -> None:
            seen.append(Statement(statement, tuple(parameters or ())))

        target = self.engine.sync_engine
        event.listen(target, "before_cursor_execute", record)
        try:
            yield seen
        finally:
            event.remove(target, "before_cursor_execute", record)

    async def stored_problems(self) -> list[str]:
        """The ``repo_access`` table against the model, row by row.

        ``problems()`` asks the API, and the reading side refuses a row
        that should not count. So a sync that WROTE such a row, or an
        event that failed to delete one, would go unnoticed there. This
        looks at the table itself: exactly the model's rows, no more.
        """
        people = {user_id: person for person, user_id in self.user_ids.items()}
        repos = {repo_id: repo for repo, repo_id in self.repo_ids.items()}
        tenants = {found: tenant for tenant, found in self.installation_ids.items()}
        async with self.factory() as session:
            rows = await session.execute(
                text(
                    "SELECT user_id, repository_id, installation_id, permission "
                    "FROM repo_access"
                )
            )
            stored = {
                (people[user], repos[repo], tenants[installation], role)
                for user, repo, installation, role in rows
            }
        expected = {
            (person, repo, tenant, role)
            for person, held in self.model.rows.items()
            for repo, (role, tenant) in held.items()
        }
        return sorted(
            [f"stored but should not be: {row}" for row in stored - expected]
            + [f"missing from the table: {row}" for row in expected - stored]
        )

    async def snapshot(self, *tables: str) -> dict[str, list[tuple[Any, ...]]]:
        """Every row of the given tables, to prove that nothing changed."""
        found: dict[str, list[tuple[Any, ...]]] = {}
        async with self.factory() as session:
            for table in tables:
                if table not in TENANT_TABLES:
                    raise AssertionError(f"not a table of this suite: {table}")
                rows = await session.execute(text(f"SELECT * FROM {table}"))  # noqa: S608
                found[table] = sorted((tuple(row) for row in rows), key=repr)
        return found


# The tables that hold what belongs to somebody.
TENANT_TABLES = (
    "installations",
    "repositories",
    "repo_access",
    "users",
    "user_credentials",
    "sessions",
)


def shown_by(answer: httpx.Response) -> str:
    """Everything an answer shows: its body and its headers."""
    headers = "\n".join(
        f"{name}: {value}" for name, value in answer.headers.multi_items()
    )
    return f"{answer.text}\n{headers}"


def plain(answer: httpx.Response) -> object:
    """An error answer without the one part that differs every time."""
    try:
        body = answer.json()
    except ValueError:
        return answer.text
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        error = {k: v for k, v in body["error"].items() if k != "request_id"}
        return {**body, "error": error}
    return body


def attach_services(
    app: FastAPI,
    factory: SessionFactory,
    clock: MovingClock,
    *,
    admins: frozenset[str],
    engine: AsyncEngine | None = None,
) -> None:
    """Put the real services on an app that was built without its startup.

    Real session lookups, real access checks, real admin checks, all on the
    test database and all on the test's clock.
    """
    app.state.session_factory = factory
    app.state.session_service = SessionService(factory, idle=IDLE, clock=clock)
    app.state.repository_service = RepositoryService(
        factory, max_age=MAX_AGE, clock=clock
    )
    app.state.admin_service = AdminService(
        factory,
        admin_github_ids=frozenset(PEOPLE[key].github_user_id for key in admins),
        clock=clock,
    )
    app.state.job_queue = FakeJobQueue()
    app.state.redis = _Pong()
    if engine is not None:
        app.state.engine = engine


async def build_world(
    app: FastAPI,
    factory: SessionFactory,
    *,
    clock: MovingClock | None = None,
    engine: AsyncEngine | None = None,
    attach: bool = True,
) -> World:
    """Two installations, five repositories, four people, everybody synced."""
    clock = clock or MovingClock()
    model = Model(clock)
    if attach:
        attach_services(app, factory, clock, admins=model.admins, engine=engine)
    world = World(
        factory=factory,
        app=app,
        clock=clock,
        model=model,
        client=httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ),
        engine=engine,
    )
    await world.install(ACME, A1, A2, S)
    await world.install(GLOBEX, B1, B2)
    for person in PEOPLE:
        await world.sign_in(person)
    for person in PEOPLE:
        await world.sync(person)
    async with factory() as session:
        repositories = await session.execute(
            select(Repository.github_repository_id, Repository.id)
        )
        by_github_id = {row.github_repository_id: row.id for row in repositories}
        installations = await session.execute(
            select(Installation.github_installation_id, Installation.id)
        )
        by_installation = {row.github_installation_id: row.id for row in installations}
    world.repo_ids = {key: by_github_id[repo.github_id] for key, repo in REPOS.items()}
    world.installation_ids = {
        key: by_installation[tenant.installation_id] for key, tenant in TENANTS.items()
    }
    return world


# --- The random walk ----------------------------------------------------------

# 10 walks of 12 events: 120 times everybody asks everything (about 6,600
# requests). Fixed, so every run and every machine does exactly the same.
WALK_SEEDS = tuple(range(10))
WALK_STEPS = 12


def possible_events(model: Model) -> list[Event]:
    """Everything that could happen next, given the state. Always in the
    same order: the choice among them must depend on the seed alone."""
    events: list[Event] = []
    for person in PEOPLE:
        if model.has_tokens[person]:
            # Twice: syncs are what makes the other events visible.
            events += [("sync", person), ("sync", person), ("revoke", person)]
        if model.signed_in[person]:
            events.append(("sign_out", person))
        else:
            events.append(("sign_in", person))
        for tenant in TENANTS:
            for repo in REPOS:
                for role in (None, "read", "admin"):
                    events.append(("say", person, tenant, repo, role))
    for tenant in TENANTS:
        if tenant in model.uninstalled:
            continue
        events.append(("unsuspend" if tenant in model.suspended else "suspend", tenant))
        for repo in REPOS:
            events += [("add", repo, tenant), ("remove", repo, tenant)]
    events += [("wait", 5), ("wait", 20), ("wait", 50)]
    return events


def walk_generator(seed: int) -> random.Random:
    """The numbers behind one walk: the same seed, the same numbers."""
    return random.Random(seed)  # noqa: S311 - a test sequence, not a secret


def choose(rng: random.Random, model: Model) -> Event:
    """One event. ``say`` is common and cheap, so it is thinned out, and an
    uninstall (which is final) is rare."""
    events = possible_events(model)
    kinds = sorted({event[0] for event in events})
    weights = {"say": 3, "sync": 4, "add": 2, "remove": 2, "wait": 2}
    kind = rng.choices(kinds, [weights.get(kind, 1) for kind in kinds])[0]
    if rng.random() < 0.04:
        alive = [t for t in TENANTS if t not in model.uninstalled]
        if alive:
            return ("uninstall", rng.choice(alive))
    return rng.choice([event for event in events if event[0] == kind])


async def apply(world: World, happening: Event) -> None:
    """Let the event happen: in the database and in the model."""
    kind, *arguments = happening
    if kind == "say":
        world.say(*arguments)
    elif kind == "wait":
        world.wait(*arguments)
    else:
        await getattr(world, kind)(*arguments)


def apply_to_model(model: Model, happening: Event) -> None:
    """The same event, in the model alone."""
    kind, *arguments = happening
    if kind == "wait":
        model.clock.advance(minutes=arguments[0])
    else:
        getattr(model, kind)(*arguments)


def planned_walk(seed: int, steps: int = WALK_STEPS) -> list[Event]:
    """The events of one walk, without a database. Which event comes next
    depends on the seed and on the model's state, on nothing else."""
    model = Model(MovingClock())
    for person in PEOPLE:
        model.sign_in(person)
        model.sync(person)
    rng = walk_generator(seed)
    events: list[Event] = []
    for _ in range(steps):
        happening = choose(rng, model)
        apply_to_model(model, happening)
        events.append(happening)
    return events


def describe(happening: Event) -> str:
    kind, *arguments = happening
    return f"{kind}({', '.join(str(argument) for argument in arguments)})"


# --- Reading SQL ----------------------------------------------------------------

_TABLE = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE)\s+([a-z_]+)")
_USER_FILTER = re.compile(r"repo_access\.user_id = \$(\d+)")


def tables_of(statement: Statement) -> set[str]:
    """The tables a statement reads or writes."""
    return set(_TABLE.findall(statement.sql))


def user_filters(statement: Statement) -> list[Any]:
    """The values ``repo_access.user_id`` is compared with in a statement."""
    return [
        statement.parameters[int(position) - 1]
        for position in _USER_FILTER.findall(statement.sql)
    ]
