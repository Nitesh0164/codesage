"""What a signed-in user is shown about the reviews of a repository.

Only through the ``RepoGrant`` of the repository, and only runs recorded under the
installation it belongs to now (``review_runs.runs_of_grant``). A run of another
repository, or of a former owner's time, does not exist here: 404, like a repository
the user may not see.

Each method is one transaction: the access check, whether the run is one of this
repository, and the read.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.permissions import Permission
from app.core.clock import Clock, utc_now
from app.core.errors import NotFoundError
from app.models import (
    ReviewRun,
    SandboxExecution,
    StoredFinding,
    StoredTest,
    ToolCallRecord,
)
from app.repositories import findings, generated_tests, review_runs, usage_ledger
from app.repositories.context import RepoGrant
from app.repositories.usage_ledger import CallUsage
from app.services.paging import rows_to_fetch, split_page
from app.services.repo_authz import RepoAuthorizer
from app.services.sessions import SignedInUser

DEFAULT_PAGE_SIZE = 50


@dataclass(frozen=True)
class RunPage:
    runs: list[ReviewRun]
    # Pass as ``before`` to get older runs; ``None`` = these were the last.
    next_before: int | None


@dataclass(frozen=True)
class RunUsage:
    calls: list[CallUsage]
    total_usd: Decimal
    # False: a call is still under way, so this is not everything yet.
    total_is_final: bool


@dataclass(frozen=True)
class TestOfRun:
    """What the model wrote for one function, and how the sandbox ran it."""

    test: StoredTest
    # None, one, or two: the second is of the repaired test.
    attempts: list[SandboxExecution]


class RunViewService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        max_age: timedelta,
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        self._authorizer = RepoAuthorizer(max_age=max_age, clock=clock)

    async def runs(
        self,
        user: SignedInUser,
        repository_id: int,
        *,
        limit: int,
        before_id: int | None = None,
    ) -> RunPage:
        """The newest runs first."""
        async with self._granted(user, repository_id) as (session, grant):
            found = await review_runs.list_runs(
                session, grant, limit=rows_to_fetch(limit), before_id=before_id
            )
        page, has_more = split_page(found, limit)
        return RunPage(runs=page, next_before=page[-1].id if has_more else None)

    async def run(
        self, user: SignedInUser, repository_id: int, run_id: int
    ) -> ReviewRun:
        async with self._granted(user, repository_id) as (session, grant):
            return await _run(session, grant, run_id)

    async def findings(
        self, user: SignedInUser, repository_id: int, run_id: int
    ) -> list[StoredFinding]:
        async with self._granted(user, repository_id) as (session, grant):
            await _run(session, grant, run_id)
            return await findings.list_findings(session, grant, run_id)

    async def tool_calls(
        self, user: SignedInUser, repository_id: int, run_id: int
    ) -> list[ToolCallRecord]:
        async with self._granted(user, repository_id) as (session, grant):
            await _run(session, grant, run_id)
            return await findings.list_tool_calls(session, grant, run_id)

    async def tests(
        self, user: SignedInUser, repository_id: int, run_id: int
    ) -> list[TestOfRun]:
        async with self._granted(user, repository_id) as (session, grant):
            await _run(session, grant, run_id)
            tests = await generated_tests.list_tests(session, grant, run_id)
            attempts = await generated_tests.list_attempts(session, grant, run_id)
        return [
            TestOfRun(one, [run for run in attempts if run.generated_test_id == one.id])
            for one in tests
        ]

    async def usage(
        self, user: SignedInUser, repository_id: int, run_id: int
    ) -> RunUsage:
        async with self._granted(user, repository_id) as (session, grant):
            await _run(session, grant, run_id)
            calls = await usage_ledger.list_calls(session, grant, run_id)
        known = [call.cost_usd for call in calls if call.cost_usd is not None]
        return RunUsage(
            calls=calls,
            total_usd=sum(known, Decimal(0)),
            total_is_final=len(known) == len(calls),
        )

    @asynccontextmanager
    async def _granted(
        self, user: SignedInUser, repository_id: int
    ) -> AsyncIterator[tuple[AsyncSession, RepoGrant]]:
        """Whoever may read the repository may see all of this. Otherwise 404."""
        async with self._sessions() as session, session.begin():
            yield (
                session,
                await self._authorizer.require_repo_access(
                    session, user, repository_id, Permission.READ
                ),
            )


async def _run(session: AsyncSession, grant: RepoGrant, run_id: int) -> ReviewRun:
    found = await review_runs.get_run(session, grant, run_id)
    if found is None:
        raise NotFoundError()
    return found
