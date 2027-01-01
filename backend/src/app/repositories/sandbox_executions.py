"""Queries for ``sandbox_executions``: taking the tests of a run, and how it ended.

A run is taken once. The rows are written before anything is started, and whoever comes
second writes none: two workers never run the same tests, and neither does one that
comes back after a crash.

Whether a run MAY be executed is not answered here but by ``review_runs.may_run_tests``.
``runs_with_tests`` only finds those worth asking about.

For the system only, and nothing here commits. What is written is checked first: the
errors of the database quote the whole row.
"""

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import (
    ColumnElement,
    String,
    exists,
    func,
    literal,
    or_,
    select,
    type_coerce,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Installation,
    Repository,
    ReviewRun,
    ReviewRunStatus,
    SandboxExecution,
    SandboxLimit,
    SandboxOutcome,
    SandboxReason,
    StoredTest,
)
from app.models.generated_test import MAX_TEST_CODE
from app.models.sandbox_execution import MAX_OUTPUT
from app.repositories.context import SystemContext
from app.repositories.findings import InvalidRecordError

PAGE = 20
_NOT_STORABLE = re.compile("[\x00\ud800-\udfff]")
_STATES_WITHOUT_END = frozenset({SandboxOutcome.STARTED, SandboxOutcome.INTERRUPTED})


@dataclass(frozen=True)
class SandboxRun:
    """Whose tests these are, and of which commit. Our ids and GitHub's."""

    run_id: int
    repository_id: int
    github_repository_id: int
    github_installation_id: int
    head_sha: str


@dataclass(frozen=True)
class TakenTest:
    id: int
    path: str
    name: str
    line: int
    # Redacted, as it was stored. Only for the sandbox.
    code: str = field(repr=False)


@dataclass(frozen=True)
class Attempt:
    """How one attempt ended."""

    test_id: int
    attempt: int
    outcome: SandboxOutcome
    reason: SandboxReason
    limit_hit: SandboxLimit | None = None
    duration_ms: int | None = None
    install_ms: int | None = None
    source_sha256: str | None = None
    # Both redacted and cut. Whoever makes them does that.
    output: str | None = field(default=None, repr=False)
    # Of attempt 2 only.
    code: str | None = field(default=None, repr=False)


async def runs_with_tests(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    finished_since: datetime,
    after: int = 0,
    only: int | None = None,
) -> list[SandboxRun]:
    """Completed reviews with tests that nobody has taken, the oldest first, a page at a
    time. Only of repositories that are approved. ``only``: this one, if it is one."""
    _require(ctx)
    found = await session.execute(
        select(
            ReviewRun.id,
            ReviewRun.repository_id,
            Repository.github_repository_id,
            Installation.github_installation_id,
            # Never None, see below. Only the type does not know.
            type_coerce(ReviewRun.head_sha, String),
        )
        .join(Repository, Repository.id == ReviewRun.repository_id)
        .join(Installation, Installation.id == ReviewRun.installation_id)
        .where(
            ReviewRun.status == ReviewRunStatus.COMPLETED,
            ReviewRun.finished_at >= finished_since,
            ReviewRun.head_sha.is_not(None),
            ReviewRun.id > after if only is None else ReviewRun.id == only,
            Repository.sandbox_approved.is_(True),
            exists().where(
                StoredTest.review_run_id == ReviewRun.id, StoredTest.code.is_not(None)
            ),
            ~exists().where(SandboxExecution.review_run_id == ReviewRun.id),
        )
        .order_by(ReviewRun.id)
        .limit(PAGE)
    )
    return [SandboxRun(*row) for row in found]


async def take_tests(
    session: AsyncSession, ctx: SystemContext, run_id: int
) -> list[TakenTest]:
    """All tests of the run, in their order. Empty: there are none, or somebody has
    taken them already."""
    _require(ctx)
    taken = await session.execute(
        insert(SandboxExecution)
        .from_select(
            ["review_run_id", "generated_test_id", "attempt", "outcome", "code_sha256"],
            select(
                StoredTest.review_run_id,
                StoredTest.id,
                literal(1),
                literal(SandboxOutcome.STARTED.value),
                StoredTest.code_sha256,
            ).where(StoredTest.review_run_id == run_id, StoredTest.code.is_not(None)),
        )
        .on_conflict_do_nothing(
            index_elements=[
                SandboxExecution.generated_test_id,
                SandboxExecution.attempt,
            ]
        )
        .returning(SandboxExecution.generated_test_id)
    )
    ids = list(taken.scalars())
    if not ids:
        return []
    found = await session.execute(
        select(
            StoredTest.id,
            StoredTest.path,
            StoredTest.name,
            StoredTest.line,
            # Never None: only those with a code were taken.
            type_coerce(StoredTest.code, String),
        )
        .where(StoredTest.id.in_(ids))
        .order_by(StoredTest.id)
    )
    return [TakenTest(*row) for row in found]


async def finish_attempts(
    session: AsyncSession, ctx: SystemContext, run_id: int, attempts: Sequence[Attempt]
) -> bool:
    """All of them in one transaction of the caller. False: a first attempt is not open
    any more, somebody else has closed it. Then the caller rolls back."""
    _require(ctx)
    for attempt in attempts:
        _check_attempt(attempt)
    # First attempts first: a second one is only added to one that is closed here.
    for attempt in sorted(attempts, key=lambda one: one.attempt):
        values = _values(attempt)
        if attempt.attempt == 1:
            closed = await session.execute(
                update(SandboxExecution)
                .where(
                    SandboxExecution.review_run_id == run_id,
                    SandboxExecution.generated_test_id == attempt.test_id,
                    SandboxExecution.attempt == 1,
                    SandboxExecution.outcome == SandboxOutcome.STARTED,
                )
                .values(**values, finished_at=func.clock_timestamp())
                .returning(SandboxExecution.id)
                .execution_options(synchronize_session=False)
            )
            if closed.scalar_one_or_none() is None:
                return False
        else:
            await session.execute(
                insert(SandboxExecution).values(
                    **values,
                    review_run_id=run_id,
                    generated_test_id=attempt.test_id,
                    attempt=attempt.attempt,
                    code_sha256=_sha256(attempt.code or ""),
                    finished_at=func.clock_timestamp(),
                )
            )
    return True


async def interrupt_run(session: AsyncSession, ctx: SystemContext, run_id: int) -> int:
    """Close what is still open of a run. How many there were."""
    _require(ctx)
    return await _interrupt(session, SandboxExecution.review_run_id == run_id)


async def interrupt_overdue(
    session: AsyncSession, ctx: SystemContext, *, before: datetime
) -> int:
    """Close what a crashed worker left open."""
    _require(ctx)
    return await _interrupt(session, SandboxExecution.created_at < before)


async def purge_sandbox_texts(
    session: AsyncSession, ctx: SystemContext, *, before: datetime
) -> int:
    """Delete what pytest said and the repaired test from every attempt made before
    then. Their hashes and the rest of the row stay. Returns how many there were."""
    _require(ctx)
    purged = await session.execute(
        update(SandboxExecution)
        .where(
            or_(
                SandboxExecution.output.is_not(None), SandboxExecution.code.is_not(None)
            ),
            SandboxExecution.created_at < before,
        )
        .values(output=None, code=None, purged_at=func.now())
        .returning(SandboxExecution.id)
        .execution_options(synchronize_session=False)
    )
    return len(purged.all())


# --- Inside ---------------------------------------------------------------------------


async def _interrupt(session: AsyncSession, which: ColumnElement[bool]) -> int:
    closed = await session.execute(
        update(SandboxExecution)
        .where(which, SandboxExecution.outcome == SandboxOutcome.STARTED)
        .values(outcome=SandboxOutcome.INTERRUPTED, finished_at=func.clock_timestamp())
        .returning(SandboxExecution.id)
        .execution_options(synchronize_session=False)
    )
    return len(closed.all())


def _values(attempt: Attempt) -> dict[str, object]:
    return {
        "outcome": attempt.outcome.value,
        "reason": attempt.reason.value,
        "limit_hit": None if attempt.limit_hit is None else attempt.limit_hit.value,
        "duration_ms": attempt.duration_ms,
        "install_ms": attempt.install_ms,
        "source_sha256": attempt.source_sha256,
        "output": attempt.output,
        "output_sha256": None if attempt.output is None else _sha256(attempt.output),
        "code": attempt.code,
    }


def _check_attempt(attempt: Attempt) -> None:
    _check("attempt", attempt.attempt in (1, 2))
    _check("outcome", attempt.outcome not in _STATES_WITHOUT_END)
    _check("code", (attempt.code is None) == (attempt.attempt == 1))
    _check_text("code", attempt.code, MAX_TEST_CODE)
    _check_text("output", attempt.output, MAX_OUTPUT)


def _check(name: str, holds: bool) -> None:
    if not holds:
        # The field, never its value.
        raise InvalidRecordError(f"{name} cannot be stored")


def _check_text(name: str, value: str | None, most: int) -> None:
    if value is not None:
        _check(name, 1 <= len(value) <= most and not _NOT_STORABLE.search(value))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _require(ctx: object) -> None:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
