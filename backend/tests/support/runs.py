"""A review run with everything around it that is not under test."""

import hashlib
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from pydantic import SecretStr
from sqlalchemy import text

from app.github.errors import PermissionEndedError
from app.github.pulls import (
    Missing,
    NotText,
    PullChanged,
    PullFileEntry,
    PullState,
    RepositoryState,
    TooLarge,
    TooManyFiles,
    Visibility,
)
from app.github.tokens import InstallationToken, TokenScope
from app.repositories.budget_reserve import database_now
from app.repositories.context import SystemContext
from app.repositories.reviews import ReceivedEvent
from app.review.diff import FileStatus
from app.review.filters import PrLimits
from app.services.consents import RequestRecord
from app.services.publisher import Reviewed
from app.services.pull_reader import PreparedReview, PullReader
from app.services.review_quota import Accepted, QuotaDefaults, accept_run
from app.services.run_processing import RunProcessor
from support.accounts import SessionFactory
from support.authz import TwoTenants, two_tenants
from support.github import DUMMY_TOKEN, NOW

TEST = SystemContext("test")
PLENTY = QuotaDefaults(50, 50)
LIMITS = PrLimits(max_files=3, max_changed_lines=50, max_bytes=5_000)

Hook = Callable[[], Awaitable[Any]]


def sha(name: str) -> str:
    return hashlib.sha1(name.encode(), usedforsecurity=False).hexdigest()


def pull(head: str = "head", **changes: Any) -> PullState:
    values: dict[str, Any] = {
        "head_sha": sha(head),
        "base_sha": sha("base"),
        "state": "open",
        "draft": False,
        "changed_files": 1,
        "additions": 1,
        "deletions": 0,
        "head_repository_id": None,
    }
    return PullState(**(values | changes))


def added(path: str, content: str, **changes: Any) -> PullFileEntry:
    """A new file, as GitHub lists it."""
    lines = content.splitlines()
    values: dict[str, Any] = {
        "path": path,
        "previous_path": None,
        "status": FileStatus.ADDED,
        "additions": len(lines),
        "deletions": 0,
        "patch": f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join("+" + x for x in lines),
        "blob_sha": None,
    }
    return PullFileEntry(**(values | changes))


class StubAuth:
    """Hands out a token of the scope it is asked for."""

    def __init__(self, github: "StubGitHub") -> None:
        self._github = github
        self.invalidated: list[int] = []

    async def get_installation_token(
        self, installation_id: int, scope: TokenScope
    ) -> InstallationToken:
        await self._github.called("token")
        return InstallationToken(
            installation_id, scope, SecretStr(DUMMY_TOKEN), NOW + timedelta(hours=1)
        )

    async def invalidate_installation(self, installation_id: int) -> int:
        self.invalidated.append(installation_id)
        return 1


class StubGitHub:
    """Stands in for ``GitHubPulls``. Every call is written down, and something
    can happen during it."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.during: dict[str, Hook] = {}
        self.pulls: list[PullState] = [pull()]
        self.entries: list[PullFileEntry] = []
        self.listings: list[TooManyFiles | PullChanged] = []
        self.texts: dict[str, str | NotText | TooLarge | Missing] = {}
        self.refs: set[str] = set()
        self.seen_as: list[Visibility | Exception] = [Visibility.PRIVATE]

    def add(self, path: str, content: str) -> None:
        self.entries.append(added(path, content))
        self.texts[path] = content

    async def called(self, name: str) -> None:
        self.calls.append(name)
        if name in self.during:
            await self.during[name]()

    async def _ask(self, name: str, still_allowed: Hook) -> None:
        # As the real one does, before every request.
        if not await still_allowed():
            raise PermissionEndedError
        await self.called(name)

    async def get_visibility(
        self, _token: Any, *, still_allowed: Hook, **_: Any
    ) -> RepositoryState:
        """The next answer; the last one stays."""
        await self._ask("visibility", still_allowed)
        seen = self.seen_as
        one = seen.pop(0) if len(seen) > 1 else seen[0]
        if isinstance(one, Exception):
            raise one
        return RepositoryState(one, NOW)

    async def get_pull(
        self, _token: Any, *, still_allowed: Hook, **_: Any
    ) -> PullState:
        await self._ask("pull", still_allowed)
        return self.pulls.pop(0) if len(self.pulls) > 1 else self.pulls[0]

    async def list_files(self, _token: Any, *, still_allowed: Hook, **_: Any) -> Any:
        await self._ask("list", still_allowed)
        return self.listings.pop(0) if self.listings else list(self.entries)

    async def get_file(
        self, _token: Any, *, path: str, ref: str, still_allowed: Hook, **_: Any
    ) -> Any:
        self.refs.add(ref)
        await self._ask(path, still_allowed)
        return self.texts[path]


REVIEWED = Reviewed(
    head_sha=sha("head"),
    findings=(),
    hidden=0,
    files_reviewed=1,
    files_left_out=0,
    files_skipped=0,
    complete=True,
    commentable={},
)


class StubPublisher:
    def __init__(self) -> None:
        self.published: list[Reviewed] = []
        self.error: Exception | None = None

    async def publish(self, _target: Any, reviewed: Reviewed, _allowed: Hook) -> None:
        if self.error is not None:
            raise self.error
        self.published.append(reviewed)


class StubReviewer:
    def __init__(self) -> None:
        self.seen: list[PreparedReview] = []
        self.answer: Any = REVIEWED
        self.during: Hook | None = None

    async def review(self, prepared: PreparedReview, _read_file: Any) -> Any:
        self.seen.append(prepared)
        if self.during is not None:
            await self.during()
        return self.answer


class RunScene:
    """Alice's repository 701: consent given, reviews on."""

    def __init__(self, t: TwoTenants) -> None:
        self.t = t
        self.github = StubGitHub()
        self.auth = StubAuth(self.github)
        self.reviewer = StubReviewer()
        self.publisher = StubPublisher()
        self._deliveries = 0

    def processor(self, **changes: Any) -> RunProcessor:
        values: dict[str, Any] = {
            "auth": self.auth,
            "reader": PullReader(self.github, LIMITS),  # type: ignore[arg-type]
            "reviewer": self.reviewer,
            "publisher": self.publisher,
            "text_version": "v1",
        }
        return RunProcessor(self.t.world.factory, **(values | changes))

    async def accept(
        self,
        *,
        number: int = 7,
        defaults: QuotaDefaults = PLENTY,
        repository_id: int | None = None,
    ) -> Accepted:
        """An event of now, accepted or blocked by the real code."""
        repository_id = repository_id or self.t.repo_a
        self._deliveries += 1
        self.t.world.clock.advance(seconds=1)
        async with self.t.world.factory() as session, session.begin():
            row = (
                await session.execute(
                    text(
                        "SELECT r.installation_id, r.reviews_switch_on_number AS n, "
                        "c.id AS consent FROM repositories r JOIN repo_consents c "
                        "ON c.repository_id = r.id AND c.revoked_at IS NULL "
                        "WHERE r.id = :id"
                    ),
                    {"id": repository_id},
                )
            ).one()
            return await accept_run(
                session,
                TEST,
                repository_id=repository_id,
                installation_id=row.installation_id,
                delivery_id=f"d-{self._deliveries}",
                pull_request_number=number,
                event=ReceivedEvent(self.t.world.clock(), row.consent, row.n),
                defaults=defaults,
                now=await database_now(session, TEST),
            )

    async def run(self, *, number: int = 7) -> int:
        return (await self.accept(number=number)).run_id

    async def row(self, run_id: int) -> Any:
        async with self.t.world.factory() as session:
            found = await session.execute(
                text("SELECT * FROM review_runs WHERE id = :id"), {"id": run_id}
            )
            return found.one()

    async def ended(self, run_id: int) -> tuple[str, str | None]:
        row = await self.row(run_id)
        return row.status, row.end_reason

    async def sql(self, statement: str, **values: Any) -> None:
        async with self.t.world.factory() as session, session.begin():
            await session.execute(text(statement), values)

    async def withdraw(self) -> None:
        await self.t.world.consent().withdraw(
            self.t.alice,
            self.t.repo_a,
            request=RequestRecord(
                method="DELETE", route="/x", request_id="request-0001"
            ),
        )


async def run_scene(factory: SessionFactory) -> RunScene:
    t = await two_tenants(factory)
    await t.world.consent().give(t.alice, t.repo_a, accepted_version="v1")
    await t.world.consent().enable_reviews(t.alice, t.repo_a)
    return RunScene(t)
