"""Works through one review run, from ``queued`` to its end.

    1. take the run                            (one transaction, committed)
    2. a token for this one repository, to read only
    3. the pull request, and its commits written down
    4. its files, reduced to what may be looked at   (``app.services.pull_reader``)
    5. the review, stored                      (``app.services.reviewer``)
    6. the review, shown on GitHub             (``app.services.publisher``)
    7. tests for what was changed, if switched on  (``app.services.test_writing``)
    8. write down how it ended

**A queued run is no permission.** ``may_process_run`` is asked before every request
to GitHub and before the code is given to the reviewer: whether the consent and the
switching on that allowed the event still hold, and whether the run is still
wanted. A newer push ends this run in the database, and the same question notices
it.

**Nothing is tried again here.** A run that failed stays failed; the next push
makes a new one.

**A finished review stays one.** The tests come after everything else, in the time that
is left. Whatever happens to them, the run is completed, also if the worker is stopped.

**A run is never left ``running``** by an error, a time limit or a stop of the
worker. What even that does not reach (the process is killed) the sweep ends.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Protocol

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.github.app_auth import GitHubAppAuth
from app.github.errors import (
    GitHubAppAuthenticationError,
    GitHubAppError,
    GitHubUnavailableError,
    PermissionEndedError,
)
from app.github.pulls import StillAllowed, pull_scope
from app.models import RunEnd
from app.repositories.budget_reserve import database_now
from app.repositories.context import SystemContext
from app.repositories.review_runs import may_process_run
from app.repositories.run_processing import (
    RunTarget,
    end_overdue,
    end_run,
    note_commits,
    queued_runs,
    start_run,
    was_reviewed,
)
from app.services.publisher import Publisher, Reviewed
from app.services.pull_reader import PreparedReview, PullReader

log = structlog.get_logger(__name__)

PROCESSING = SystemContext("run_processing")

# An older one is not started: the pull request may be long done. The sweep ends it,
# and it does not count toward the quota.
MAX_WAIT = timedelta(hours=1)
# For everything, the review included.
RUN_TIMEOUT = timedelta(minutes=15)
# Longer than any run can take. What is still "running" then, nobody works on.
STUCK_AFTER = timedelta(minutes=20)
# After a review this much of its time is kept for storing what was written. With less
# than twice as much left nothing is begun: a call that is cut off is paid in full.
STORING_TIME = timedelta(seconds=30)
# To write down the end while the worker is being stopped.
LAST_WORDS = timedelta(seconds=5)
# So many at once. The rest waits in PostgreSQL.
MAX_AT_ONCE = 2

COMPLETED = "completed"
BUSY = "busy"
NOT_QUEUED = "not_queued"
# Somebody else ended it while we worked: a newer push, most likely.
TAKEN_OVER = "taken_over"


# A file the change does not touch, at the reviewed commit. NOT redacted. Permission is
# asked in there.
ReadFile = Callable[[str], Awaitable[str | None]]


class Reviewer(Protocol):
    async def review(
        self, prepared: PreparedReview, read_file: ReadFile
    ) -> RunEnd | Reviewed:
        """Has to ask for permission itself before every call it makes."""
        ...


class AfterReview(Protocol):
    async def write(
        self, prepared: PreparedReview, *, still_allowed: StillAllowed, seconds: float
    ) -> int:
        """Has to ask for permission itself before every call it makes."""
        ...


class RunProcessor:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        auth: GitHubAppAuth,
        reader: PullReader,
        reviewer: Reviewer | None,
        publisher: Publisher,
        text_version: str,
        tests: AfterReview | None = None,
        timeout: timedelta = RUN_TIMEOUT,
    ) -> None:
        if not timedelta(0) < timeout < STUCK_AFTER:
            raise ValueError("a run has to end before the sweep takes it for stuck")
        self._sessions = session_factory
        self._auth = auth
        self._reader = reader
        self._reviewer = reviewer
        self._publisher = publisher
        # The only version for which a consent counts.
        self._text_version = text_version
        # None: switched off.
        self._tests = tests
        self._timeout = timeout
        self._under_way = 0

    async def process(self, run_id: int) -> str:
        """Returns what became of it, for the log."""
        if self._under_way >= MAX_AT_ONCE:
            return BUSY
        self._under_way += 1
        try:
            return await self._process(run_id)
        finally:
            self._under_way -= 1

    async def _process(self, run_id: int) -> str:
        started = time.monotonic()
        async with self._sessions() as session, session.begin():
            now = await database_now(session, PROCESSING)
            target = await start_run(
                session, PROCESSING, run_id, accepted_since=now - MAX_WAIT, now=now
            )
        if target is None:
            return NOT_QUEUED

        # Every error has a word of its own; what is left is being cancelled.
        end: RunEnd | None = RunEnd.INTERRUPTED
        try:
            result = await self._guarded(target)
            if isinstance(result, RunEnd):
                end = result
            else:
                # The review is done and shown. From here on nothing changes that.
                end = None
                await self._write_tests(target, result, started)
        finally:
            # Also when this job is being cancelled: shielded, and not for long.
            counted = await self._write_end(target, end)
            log.info(
                "review_run_ended",
                review_run_id=run_id,
                outcome=(COMPLETED if end is None else end.value)
                if counted
                else TAKEN_OVER,
                duration_ms=round((time.monotonic() - started) * 1000),
            )
        if not counted:
            return TAKEN_OVER
        return COMPLETED if end is None else end.value

    async def _write_end(self, target: RunTarget, end: RunEnd | None) -> bool:
        async def write() -> bool:
            async with self._sessions() as session, session.begin():
                now = await database_now(session, PROCESSING)
                return await end_run(session, PROCESSING, target.run_id, end, now=now)

        writing = asyncio.create_task(write())
        try:
            return await asyncio.shield(writing)
        except asyncio.CancelledError:
            await asyncio.wait({writing}, timeout=LAST_WORDS.total_seconds())
            raise

    async def _write_tests(
        self, target: RunTarget, prepared: PreparedReview, started: float
    ) -> None:
        """Raises nothing but a cancellation."""
        left = self._timeout.total_seconds() - (time.monotonic() - started)
        storing = STORING_TIME.total_seconds()
        if self._tests is None:
            return
        if left <= 2 * storing:
            log.info("no_time_for_tests", review_run_id=target.run_id)
            return

        async def still_allowed() -> bool:
            return await self._may_go_on(target)

        try:
            async with asyncio.timeout(left):
                await self._tests.write(
                    prepared, still_allowed=still_allowed, seconds=left - storing
                )
            return
        except Exception as exc:
            problem = type(exc).__name__
        log.warning("tests_failed", review_run_id=target.run_id, error_type=problem)

    async def _guarded(self, target: RunTarget) -> RunEnd | PreparedReview:
        """Every error becomes one of our words. Its text may hold code."""
        try:
            async with asyncio.timeout(self._timeout.total_seconds()):
                return await self._work(target)
        except PermissionEndedError:
            return RunEnd.NOT_AUTHORIZED
        except TimeoutError:
            end, error = RunEnd.TIMED_OUT, "TimeoutError"
        except GitHubUnavailableError as exc:
            end, error = RunEnd.GITHUB_UNAVAILABLE, type(exc).__name__
        except GitHubAppError as exc:
            if isinstance(exc, GitHubAppAuthenticationError):
                await self._forget_token(target)
            end, error = RunEnd.GITHUB_REFUSED, type(exc).__name__
        except Exception as exc:
            end, error = RunEnd.INTERNAL_ERROR, type(exc).__name__
        log.warning(
            "review_run_failed",
            review_run_id=target.run_id,
            error_type=error,
            end_reason=end.value,
        )
        return end

    async def _forget_token(self, target: RunTarget) -> None:
        """Revoked before its time. Nobody else should be given it."""
        try:
            await self._auth.invalidate_installation(target.github_installation_id)
        except Exception as exc:
            # The cache is down. The token ends by itself within the hour.
            log.warning("token_not_forgotten", error_type=type(exc).__name__)

    async def _work(self, target: RunTarget) -> RunEnd | PreparedReview:
        """What was reviewed, or why there is no review."""

        async def still_allowed() -> bool:
            return await self._may_go_on(target)

        if self._reviewer is None:
            # Nothing is fetched for nobody.
            return RunEnd.NO_REVIEWER
        if not await still_allowed():
            return RunEnd.NOT_AUTHORIZED
        token = await self._auth.get_installation_token(
            target.github_installation_id, pull_scope(target.github_repository_id)
        )
        pull = await self._reader.open_pull(token, target, still_allowed)
        if isinstance(pull, RunEnd):
            return pull
        listed = await self._reader.list_files(token, target, pull, still_allowed)
        if isinstance(listed, RunEnd):
            return listed
        pull, entries = listed

        async with self._sessions() as session, session.begin():
            known = await was_reviewed(
                session,
                PROCESSING,
                target,
                head_sha=pull.head_sha,
                base_sha=pull.base_sha,
            )
            noted = await note_commits(
                session,
                PROCESSING,
                target,
                head_sha=pull.head_sha,
                base_sha=pull.base_sha,
                now=await database_now(session, PROCESSING),
            )
        if not noted:
            return RunEnd.NOT_AUTHORIZED
        if known:
            return RunEnd.ALREADY_REVIEWED

        prepared = await self._reader.prepare(
            token, target, pull, entries, still_allowed
        )
        if isinstance(prepared, RunEnd):
            return prepared
        # Reading the last file took its time as well.
        if not await still_allowed():
            return RunEnd.NOT_AUTHORIZED

        async def read_file(path: str) -> str | None:
            return await self._reader.read_other(
                token, target, pull, path, still_allowed
            )

        reviewed = await self._reviewer.review(prepared, read_file)
        if isinstance(reviewed, RunEnd):
            return reviewed
        return await self._publish(target, reviewed, still_allowed) or prepared

    async def _publish(
        self, target: RunTarget, reviewed: Reviewed, still_allowed: StillAllowed
    ) -> RunEnd | None:
        error: str | None = None
        try:
            await self._publisher.publish(target, reviewed, still_allowed)
        except PermissionEndedError:
            raise
        except GitHubAppError as exc:
            if isinstance(exc, GitHubAppAuthenticationError):
                await self._forget_token(target)
            error = type(exc).__name__
        if error is None:
            return None
        log.warning(
            "review_not_published", review_run_id=target.run_id, error_type=error
        )
        return RunEnd.NOT_PUBLISHED

    async def _may_go_on(self, target: RunTarget) -> bool:
        async with self._sessions() as session:
            return await may_process_run(
                session,
                PROCESSING,
                run_id=target.run_id,
                repository_id=target.repository_id,
                current_version=self._text_version,
            )


class RunSweep:
    """Finds the runs whose job got lost, and ends those nobody will finish.

    Works without the GitHub App: it asks the database only.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def sweep(self) -> list[int]:
        """End what is overdue; return what waits."""
        async with self._sessions() as session, session.begin():
            now = await database_now(session, PROCESSING)
            too_old, stuck = await end_overdue(
                session,
                PROCESSING,
                queued_before=now - MAX_WAIT,
                started_before=now - STUCK_AFTER,
                now=now,
            )
        if too_old or stuck:
            log.warning("runs_overdue", too_old=too_old, stuck=stuck)
        return await self.waiting()

    async def waiting(self) -> list[int]:
        """The next runs to start, no more than can be worked on at once."""
        async with self._sessions() as session:
            return await queued_runs(session, PROCESSING, limit=MAX_AT_ONCE)
