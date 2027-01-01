"""Queries for the tests the model wrote (``generated_tests``).

The same rules as for ``findings``: only the system writes, only while the run is
``running``, and once per run. A user reads with the ``RepoGrant`` of the repository,
and a run counts only under the installation the repository belongs to NOW. Everything
is checked before it is sent to the database, whose own errors quote the whole row.

Nothing here commits.
"""

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import exists, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    GeneratedTestStatus,
    NoTestReason,
    ReviewRun,
    ReviewRunStatus,
    SandboxExecution,
    StoredTest,
)
from app.models.generated_test import (
    MAX_ATTEMPTS,
    MAX_TEST_CODE,
    MAX_TEST_NAME,
    MAX_TEST_PATH,
)
from app.repositories.context import RepoGrant, SystemContext, require_grant
from app.repositories.findings import InvalidRecordError, Stored
from app.repositories.review_runs import runs_of_grant

# More than a run is ever given (``testgen.targets.MAX_TARGETS``).
MAX_TESTS = 20
_MAX_INTEGER = 2**31 - 1
_NOT_STORABLE = re.compile("[\x00\ud800-\udfff]")


@dataclass(frozen=True)
class NewTest:
    """For one function: ``code``, or the ``reason`` why there is none."""

    path: str
    name: str
    line: int
    attempts: int
    # Redacted. Whoever makes it does that.
    code: str | None = field(default=None, repr=False)
    reason: NoTestReason | None = None


def _require(ctx: object) -> None:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")


async def add_tests(
    session: AsyncSession, ctx: SystemContext, run_id: int, tests: Sequence[NewTest]
) -> Stored:
    """All of a run, in this order. Once per run; what is there stays as it is."""
    _require(ctx)
    if len(tests) > MAX_TESTS:
        raise InvalidRecordError("too many tests")
    if len({(new.path, new.name) for new in tests}) != len(tests):
        raise InvalidRecordError("two tests for one function")
    rows = [_row(run_id, new) for new in tests]
    # A second call waits here, and also whoever wants to end the run.
    running = await session.execute(
        select(ReviewRun.id)
        .where(ReviewRun.id == run_id, ReviewRun.status == ReviewRunStatus.RUNNING)
        .with_for_update(key_share=True)
    )
    if running.scalar_one_or_none() is None:
        return Stored.NOT_RUNNING
    # A statement of its own: it sees what was committed while the first one waited.
    there = await session.execute(
        select(exists().where(StoredTest.review_run_id == run_id))
    )
    if there.scalar_one():
        return Stored.ALREADY_THERE
    if rows:
        await session.execute(insert(StoredTest).values(rows))
    return Stored.STORED


async def purge_test_code(
    session: AsyncSession, ctx: SystemContext, *, before: datetime
) -> int:
    """Delete the code of every test made before then. Its hash and the rest of the row
    stay. Returns how many there were."""
    _require(ctx)
    purged = await session.execute(
        update(StoredTest)
        .where(StoredTest.code.is_not(None), StoredTest.created_at < before)
        .values(code=None, code_purged_at=func.now())
        .returning(StoredTest.id)
        .execution_options(synchronize_session=False)
    )
    return len(purged.all())


async def list_tests(
    session: AsyncSession, ctx: RepoGrant, run_id: int
) -> list[StoredTest]:
    """Those of one run of the grant's repository. Any permission will do. A run of
    another repository is an empty answer, like one that does not exist."""
    grant = require_grant(session, ctx)
    _check_run_id(run_id)
    found = await session.execute(
        runs_of_grant(grant)
        .where(ReviewRun.id == run_id)
        .join(StoredTest, StoredTest.review_run_id == ReviewRun.id)
        .with_only_columns(StoredTest)
        .order_by(StoredTest.id)
    )
    return list(found.scalars())


async def list_attempts(
    session: AsyncSession, ctx: RepoGrant, run_id: int
) -> list[SandboxExecution]:
    """How the sandbox ran the tests of one run. The same filter as ``list_tests``."""
    grant = require_grant(session, ctx)
    _check_run_id(run_id)
    found = await session.execute(
        runs_of_grant(grant)
        .where(ReviewRun.id == run_id)
        .join(SandboxExecution, SandboxExecution.review_run_id == ReviewRun.id)
        .with_only_columns(SandboxExecution)
        .order_by(SandboxExecution.generated_test_id, SandboxExecution.attempt)
    )
    return list(found.scalars())


# --- Checks ---------------------------------------------------------------------------


def _row(run_id: int, new: NewTest) -> dict[str, object]:
    _check_text("path", new.path, MAX_TEST_PATH)
    _check_text("name", new.name, MAX_TEST_NAME)
    # `type(...) is int`: True is an int in Python.
    _check("line", type(new.line) is int and 0 < new.line <= _MAX_INTEGER)
    least = 0 if new.code is None else 1
    _check(
        "attempts", type(new.attempts) is int and least <= new.attempts <= MAX_ATTEMPTS
    )
    if new.code is None:
        _check("reason", type(new.reason) is NoTestReason)
        status, digest = GeneratedTestStatus.NOT_GENERATED, None
    else:
        _check("reason", new.reason is None)
        _check_text("code", new.code, MAX_TEST_CODE)
        status = GeneratedTestStatus.GENERATED
        digest = hashlib.sha256(new.code.encode("utf-8")).hexdigest()
    return {
        "review_run_id": run_id,
        "path": new.path,
        "name": new.name,
        "line": new.line,
        "status": status.value,
        "reason": None if new.reason is None else new.reason.value,
        "attempts": new.attempts,
        "code": new.code,
        "code_sha256": digest,
    }


def _check_run_id(run_id: object) -> None:
    if type(run_id) is not int:
        raise TypeError("a run id is a number")


def _check(name: str, holds: bool) -> None:
    if not holds:
        # The field, never its value.
        raise InvalidRecordError(f"{name} cannot be stored")


def _check_text(name: str, value: str, most: int) -> None:
    _check(name, type(value) is str and 1 <= len(value) <= most)
    # PostgreSQL has no zero character, and half a character is no text.
    _check(name, not _NOT_STORABLE.search(value))
