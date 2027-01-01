"""The generated tests of a finished review in the sandbox: taken once, asked about at
every step, judged and stored (migration 0018).

On PostgreSQL. Docker, GitHub and the model are stand-ins: nothing is started, fetched
or asked here.
"""

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from structlog.testing import capture_logs

from app.github.errors import GitHubAppAuthenticationError, GitHubUnavailableError
from app.github.pulls import Missing
from app.llm.types import LlmAnswer, LlmFailure, LlmRequest
from app.models import (
    LlmOutcome,
    LlmTask,
    SandboxExecution,
    SandboxLimit,
    SandboxOutcome,
    SandboxReason,
)
from app.models.base import Base
from app.models.generated_test import MAX_TEST_CODE
from app.models.sandbox_execution import MAX_OUTPUT
from app.repositories import sandbox_executions as store
from app.repositories.context import UserContext
from app.repositories.findings import InvalidRecordError, Stored
from app.repositories.generated_tests import NewTest, add_tests
from app.repositories.review_runs import may_run_tests
from app.repositories.run_processing import end_run, start_run
from app.repositories.sandbox_executions import Attempt
from app.sandbox import runner
from app.sandbox.engine import EngineError, EngineProblem, Found, Need
from app.sandbox.execute import Reason, Verdict
from app.sandbox.specs import LABEL
from app.services import sandbox_runs
from app.services.retention import RetentionService
from app.services.sandbox_runs import (
    BUSY,
    DONE,
    EXECUTION_TIMEOUT,
    INTERRUPTED,
    NO_DOCKER,
    NO_SOURCE,
    NOT_ALLOWED,
    NOT_WAITING,
    STUCK_AFTER,
    TAKEN_OVER,
    SandboxRuns,
)
from support.accounts import SessionFactory
from support.database import (
    APP_TABLES,
    downgrade_test_database,
    upgrade_test_database,
)
from support.runs import TEST, RunScene, run_scene, sha
from support.sandbox import FakeEngine, Plan

pytestmark = pytest.mark.db

MARK = "CODE-MARKER-3c7e"
LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)
# Made up, and put together so that no scanner takes it for a real one.
PLANTED = "ghp" + "_" + "aB3dE6gH9j" * 4

PRICES = f"""\
import json

from shop.tax import rate


def total(x):
    return x * rate()  # {MARK}


class Cart:
    def add(self, x):
        return x
"""
TOTAL = "from shop.prices import total\n\n\ndef test_a():\n    assert total(1) == 2\n"
CART = (
    "from shop.prices import Cart\n\n\ndef test_a():\n    assert Cart().add(1) == 1\n"
)
REPAIRED = TOTAL.replace("== 2", "== 3")

FILES = {
    "shop/__init__.py": "from .money import Money\n",
    "shop/money.py": "class Money: ...\n",
    "shop/prices.py": PRICES,
    "shop/tax.py": "def rate():\n    return 2\n",
    "shop/unused.py": "x = 1\n",
}


def report(inside: str = "", name: str = "test_a") -> bytes:
    case = f'<testcase name="{name}">{inside}</testcase>'
    return f"<testsuites><testsuite>{case}</testsuite></testsuites>".encode()


def failure(message: str = "assert 1 == 2") -> bytes:
    return report(f'<failure message="{message}">E {MARK}</failure>')


PASSES = Plan(0, report())
FAILS = Plan(1, failure(), b"said by pytest")
HANGS = Plan(never_ends=True)


def answer(code: str | None, **changes: Any) -> LlmAnswer:
    import json

    values: dict[str, Any] = {
        "text": json.dumps({"code": code}),
        "truncated": False,
        "simulated": False,
    }
    return LlmAnswer(**(values | changes))


@dataclass
class Model:
    answers: list[Any] = field(default_factory=list)
    requests: list[LlmRequest] = field(default_factory=list)

    async def ask(self, request: LlmRequest) -> Any:
        self.requests.append(request)
        one = self.answers.pop(0)
        if isinstance(one, Exception):
            raise one
        return one


class Scene:
    """Alice's private repository 701, approved, with the sandbox switched on."""

    def __init__(self, s: RunScene, work_root: Path, make_settings: Any) -> None:
        self.s = s
        self.engine = FakeEngine()
        self.model = Model()
        self.work_root = work_root
        self.make_settings = make_settings
        self.connects: list[Any] = []
        s.github.texts |= FILES

    def runs(self, **changes: Any) -> SandboxRuns:
        values: dict[str, Any] = {
            "connect": self._connect,
            "auth": self.s.auth,
            "pulls": _Pulls(self.s.github),
            "ask": self.model.ask,
            "text_version": "v1",
            "work_root": self.work_root,
            "poll_seconds": 0.001,
        }
        return SandboxRuns(
            self.s.t.world.factory, self.make_settings(), **(values | changes)
        )

    def _connect(self) -> FakeEngine:
        if self.connects and (problem := self.connects.pop(0)):
            raise EngineError(problem)
        return self.engine

    async def finished(
        self, *tests: NewTest, number: int = 7, completed: bool = True
    ) -> int:
        run_id = await self.s.run(number=number)
        factory = self.s.t.world.factory
        async with factory() as session, session.begin():
            now = (await session.execute(text("SELECT now()"))).scalar_one()
            assert await start_run(
                session, TEST, run_id, accepted_since=LONG_AGO, now=now
            )
            new = tests or (TOTAL_TEST,)
            assert await add_tests(session, TEST, run_id, new) is Stored.STORED
        await self.s.sql(
            "UPDATE review_runs SET head_sha = :head, base_sha = :base WHERE id = :id",
            head=sha("head"),
            base=sha("base"),
            id=run_id,
        )
        if completed:
            async with factory() as session, session.begin():
                assert await end_run(session, TEST, run_id, None, now=now)
        return run_id

    async def rows(self) -> list[Any]:
        async with self.s.t.world.factory() as session:
            found = await session.execute(
                text("SELECT * FROM sandbox_executions ORDER BY id")
            )
            return list(found.all())

    async def ends(self) -> list[tuple[int, str, str | None]]:
        return [(r.attempt, r.outcome, r.reason) for r in await self.rows()]

    def nothing_is_left(self) -> bool:
        return not self.engine.containers and not list(self.work_root.iterdir())


class _Pulls:
    """``StubGitHub``, in which a file may be missing."""

    def __init__(self, github: Any) -> None:
        self._github = github

    async def get_file(self, *args: Any, path: str, **rest: Any) -> Any:
        self._github.texts.setdefault(path, Missing())
        return await self._github.get_file(*args, path=path, **rest)

    async def get_visibility(self, *args: Any, **rest: Any) -> Any:
        return await self._github.get_visibility(*args, **rest)


def _line(name: str) -> int:
    return PRICES.split("\n").index(name) + 1


TOTAL_TEST = NewTest("shop/prices.py", "total", _line("def total(x):"), 1, code=TOTAL)
CART_TEST = NewTest(
    "shop/prices.py", "Cart.add", _line("    def add(self, x):"), 1, code=CART
)


async def _scene(factory: SessionFactory, tmp_path: Path, make_settings: Any) -> Scene:
    s = await run_scene(factory)
    await s.sql(
        "UPDATE repositories SET private = true, sandbox_approved = true "
        "WHERE id = :id",
        id=s.t.repo_a,
    )
    await s.sql("UPDATE app_settings SET sandbox_enabled = true")
    return Scene(s, tmp_path, make_settings)


@pytest.fixture
async def s(
    session_factory: SessionFactory, tmp_path: Path, make_settings: Any
) -> Scene:
    return await _scene(session_factory, tmp_path, make_settings)


@pytest.fixture
async def live(
    committing_sessions: SessionFactory, tmp_path: Path, make_settings: Any
) -> Scene:
    return await _scene(committing_sessions, tmp_path, make_settings)


# --- From the beginning to the end ----------------------------------------------------


async def test_a_test_that_passes_is_kept(s: Scene) -> None:
    run_id = await s.finished()
    s.engine.plans = [PASSES]
    runs = s.runs()

    assert await runs.next_waiting() == run_id
    with capture_logs() as logs:
        assert await runs.execute(run_id) == DONE

    [row] = await s.rows()
    assert (row.review_run_id, row.attempt) == (run_id, 1)
    assert (row.outcome, row.reason, row.limit_hit) == ("kept", "passed", None)
    assert row.code_sha256 == hashlib.sha256(TOTAL.encode()).hexdigest()
    assert row.duration_ms is not None and row.install_ms is None
    assert row.source_sha256 and row.finished_at >= row.created_at
    assert (row.output, row.output_sha256, row.code) == (None, None, None)
    # Once.
    assert await runs.next_waiting() is None
    assert await runs.execute(run_id) == NOT_WAITING
    assert len(s.engine.specs) == 1
    assert s.model.requests == []
    assert s.nothing_is_left()
    assert MARK not in str(logs)
    assert s.s.github.refs == {sha("head")}


async def test_it_sees_what_it_imports_and_nothing_else(s: Scene) -> None:
    s.engine.plans = [PASSES]
    await s.runs().execute(await s.finished())
    assert s.engine.seen["/src"] == {
        "shop/__init__.py",
        "shop/money.py",
        "shop/prices.py",
        "shop/tax.py",
    }


async def test_one_repair_and_it_is_kept(s: Scene) -> None:
    run_id = await s.finished()
    s.engine.plans = [FAILS, PASSES]
    s.model.answers = [answer(REPAIRED)]

    assert await s.runs().execute(run_id) == DONE

    first, second = await s.rows()
    assert (first.outcome, first.reason) == ("repaired", "expectation_not_met")
    assert MARK in first.output and first.code is None
    assert (second.attempt, second.outcome, second.reason) == (2, "kept", "passed")
    assert second.code == REPAIRED
    assert second.code_sha256 == hashlib.sha256(REPAIRED.encode()).hexdigest()
    assert second.generated_test_id == first.generated_test_id
    assert second.source_sha256 == first.source_sha256
    [request] = s.model.requests
    assert request.task is LlmTask.TESTS
    assert (request.review_run_id, request.repository_id) == (run_id, s.s.t.repo_a)
    assert "said by pytest" in request.content


async def test_it_still_fails_and_is_a_candidate_with_evidence(s: Scene) -> None:
    run_id = await s.finished(TOTAL_TEST, CART_TEST)
    secret = failure(f"assert '{PLANTED}' == 2")
    # The second one: the model says that the test is right.
    s.engine.plans = [FAILS, Plan(1, secret), FAILS]
    s.model.answers = [answer(REPAIRED), answer(None)]

    assert await s.runs().execute(run_id) == DONE

    assert await s.ends() == [
        (1, "repaired", "expectation_not_met"),
        (1, "regression_candidate", "expectation_not_met"),
        (2, "regression_candidate", "expectation_not_met"),
    ]
    rows = await s.rows()
    for row in rows:
        assert row.output.startswith("test_a\n")
        assert row.output_sha256 == hashlib.sha256(row.output.encode()).hexdigest()
    assert PLANTED not in str(rows) and "[REDACTED:" in rows[2].output


@pytest.mark.parametrize(
    "plan, reason, limit",
    [
        (Plan(137, out_of_memory=True), "out_of_memory", "memory"),
        (Plan(0, b"no report"), "odd_report", None),
        (HANGS, "timed_out", "time"),
    ],
)
async def test_what_says_nothing_is_discarded(
    s: Scene, monkeypatch: pytest.MonkeyPatch, plan: Plan, reason: str, limit: str
) -> None:
    monkeypatch.setattr("app.sandbox.specs.TEST_SECONDS", 0.02)
    s.engine.plans = [plan]
    assert await s.runs().execute(await s.finished()) == DONE
    [row] = await s.rows()
    assert (row.outcome, row.reason, row.limit_hit) == ("discarded", reason, limit)


async def test_packages_are_fetched_once_and_their_end_is_kept(s: Scene) -> None:
    s.s.github.texts["requirements.txt"] = "left-pad==1.0\nshop==1\n"
    s.s.github.texts["shop/prices.py"] = PRICES.replace("json", "left_pad")
    s.engine.plans = [Plan(1)]
    assert await s.runs().execute(await s.finished(TOTAL_TEST, CART_TEST)) == DONE
    for row in await s.rows():
        assert (row.outcome, row.reason) == ("discarded", "packages_failed")
        assert row.install_ms is not None and row.duration_ms is None
    assert len(s.engine.specs) == 1
    # Nobody looked for a package of somebody else in the repository.
    assert not any("left_pad" in path for path in s.s.github.calls)


@pytest.mark.parametrize(
    "bad",
    [
        replace(TOTAL_TEST, code=TOTAL.replace("== 2", "== '[REDACTED:github_token]'")),
        replace(TOTAL_TEST, code="import os\n" + TOTAL),
        replace(TOTAL_TEST, name="other"),
        replace(TOTAL_TEST, line=999),
        replace(TOTAL_TEST, path="shop/gone.py"),
        # A test file: nobody could have written a test for it.
        replace(TOTAL_TEST, path="tests/test_x.py"),
        replace(TOTAL_TEST, path="secrets.py"),
    ],
)
async def test_what_cannot_be_run_does_not_stop_the_others(
    s: Scene, bad: NewTest
) -> None:
    s.engine.plans = [PASSES]
    assert await s.runs().execute(await s.finished(bad, CART_TEST)) == DONE
    assert await s.ends() == [
        (1, "discarded", "not_runnable"),
        (1, "kept", "passed"),
    ]


# --- Repairing ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "said, calls",
    [
        # After these two nobody is asked again.
        (LlmFailure(LlmOutcome.TIMEOUT), 1),
        (answer(None, simulated=True), 1),
        (OSError(MARK), 1),
        # After these the next test has its chance.
        (answer("import os\n"), 2),
        (answer(REPAIRED.replace("== 3", f"== '{PLANTED}'")), 2),
        (answer(REPAIRED.replace("== 3", "== '[REDACTED:x]'")), 2),
    ],
)
async def test_without_a_repair_it_is_discarded(
    s: Scene, said: Any, calls: int
) -> None:
    run_id = await s.finished(TOTAL_TEST, CART_TEST)
    s.engine.plans = [FAILS, FAILS]
    s.model.answers = [said, said]
    with capture_logs() as logs:
        assert await s.runs().execute(run_id) == DONE
    assert await s.ends() == [(1, "discarded", "not_repaired")] * 2
    assert len(s.model.requests) == calls
    assert MARK not in str(logs)


async def test_what_is_not_in_the_sandbox_is_no_regression(s: Scene) -> None:
    """And it is not repaired: that would cost money and change nothing."""
    s.engine.plans = [Plan(1, failure("FileNotFoundError: rates.json"), b"said")]
    assert await s.runs().execute(await s.finished()) == DONE
    assert await s.ends() == [(1, "discarded", "missing_in_sandbox")]
    assert s.model.requests == []
    assert len(s.engine.specs) == 1


@pytest.mark.parametrize("used", ["input_tokens", "max_output_tokens"])
async def test_a_repair_gets_what_the_review_has_left(
    s: Scene, monkeypatch: pytest.MonkeyPatch, used: str
) -> None:
    from app.repositories.usage_ledger import RunTokens

    settings = s.make_settings()

    async def tokens(*_: Any) -> RunTokens:
        if used == "input_tokens":
            return RunTokens(settings.llm_max_input_tokens_per_run, 0)
        return RunTokens(0, settings.llm_max_output_tokens_per_run)

    monkeypatch.setattr(sandbox_runs, "tokens_of_run", tokens)
    s.engine.plans = [FAILS]
    assert await s.runs().execute(await s.finished()) == DONE
    assert await s.ends() == [(1, "discarded", "not_repaired")]
    assert s.model.requests == []


# --- Whether it may -------------------------------------------------------------------


async def _newer_run(s: Scene) -> None:
    await s.s.run()


async def _off(s: Scene) -> None:
    await s.s.t.world.consent().disable_reviews(s.s.t.alice, s.s.t.repo_a)


def _sql(statement: str) -> Callable[[Scene], Awaitable[None]]:
    async def change(s: Scene) -> None:
        await s.s.sql(statement)

    return change


ENDS: dict[str, Callable[[Scene], Awaitable[None]]] = {
    "consent": lambda s: s.s.withdraw(),
    "reviews": _off,
    "newest": _newer_run,
    "approved": _sql("UPDATE repositories SET sandbox_approved = false"),
    "private": _sql("UPDATE repositories SET private = false"),
    "switch": _sql("UPDATE app_settings SET sandbox_enabled = false"),
}


@pytest.mark.parametrize("name", ENDS)
async def test_each_condition_alone_stops_everything(s: Scene, name: str) -> None:
    run_id = await s.finished()
    await ENDS[name](s)
    s.s.github.calls.clear()

    assert await s.runs().next_waiting() is None
    assert await s.runs().execute(run_id) in (NOT_ALLOWED, NOT_WAITING)

    assert await s.rows() == []
    assert s.s.github.calls == [] and s.engine.specs == []


@pytest.mark.parametrize("name", ENDS)
@pytest.mark.parametrize("when", ["token", "requirements.txt", "shop/tax.py"])
async def test_it_ends_while_the_files_are_read(s: Scene, name: str, when: str) -> None:
    run_id = await s.finished()
    s.s.github.during[when] = lambda: ENDS[name](s)
    assert await s.runs().execute(run_id) == NOT_ALLOWED
    # The first token is for the question whether the repository is private. At that
    # moment nothing is taken yet.
    closed = [] if when == "token" else [(1, "discarded", "not_allowed")]
    assert await s.ends() == closed
    assert s.engine.specs == []


@pytest.mark.parametrize("name", ENDS)
async def test_it_ends_between_two_containers(s: Scene, name: str) -> None:
    run_id = await s.finished(TOTAL_TEST, CART_TEST)
    s.engine.plans = [FAILS]
    s.engine.pauses["output"] = lambda: ENDS[name](s)

    assert await s.runs().execute(run_id) == NOT_ALLOWED

    # Not one more container, no question to the model, and nothing of the first one.
    assert len(s.engine.specs) == 1
    assert s.model.requests == []
    assert await s.ends() == [(1, "discarded", "not_allowed")] * 2
    assert {(row.output, row.code) for row in await s.rows()} == {(None, None)}
    assert s.nothing_is_left()


async def test_it_ends_while_the_model_repairs(s: Scene) -> None:
    run_id = await s.finished()
    s.engine.plans = [FAILS]

    async def ask(_: LlmRequest) -> LlmAnswer:
        await s.s.withdraw()
        return answer(REPAIRED)

    assert await s.runs(ask=ask).execute(run_id) == NOT_ALLOWED
    assert len(s.engine.specs) == 1
    [row] = await s.rows()
    assert (row.outcome, row.reason, row.output) == ("discarded", "not_allowed", None)


# Before GitHub is asked whether it is private, and before the files.
@pytest.mark.parametrize("which", [2, 4])
async def test_a_question_without_an_answer_is_a_no(
    s: Scene, monkeypatch: pytest.MonkeyPatch, which: int
) -> None:
    run_id = await s.finished()
    real, asked = may_run_tests, []

    async def broken(*args: Any, **rest: Any) -> bool:
        asked.append(1)
        if len(asked) == which:
            raise OSError(MARK)
        return await real(*args, **rest)

    monkeypatch.setattr(sandbox_runs, "may_run_tests", broken)
    with capture_logs() as logs:
        assert await s.runs().execute(run_id) == NOT_ALLOWED
    assert s.engine.specs == []
    assert MARK not in str(logs) and "sandbox_gate_error" in str(logs)


async def test_only_a_completed_review_that_is_not_too_old(s: Scene) -> None:
    running = await s.finished(completed=False)
    assert await s.runs().next_waiting() is None
    assert await s.runs().execute(running) == NOT_WAITING
    await s.s.sql("UPDATE review_runs SET status = 'superseded'")
    old = await s.finished(number=8)
    await s.s.sql(
        "UPDATE review_runs SET finished_at = now() - interval '121 minutes' "
        "WHERE id = :id",
        id=old,
    )
    assert await s.runs().execute(old) == NOT_WAITING
    assert await s.runs().execute(old + 1) == NOT_WAITING
    assert s.engine.specs == []


async def test_those_that_may_not_do_not_hide_the_others(
    s: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "PAGE", 2)
    for _ in range(4):
        # Each one replaces the one before.
        last = await s.finished()
    assert await s.runs().next_waiting() == last


# --- Once, and one at a time ----------------------------------------------------------


async def test_two_workers_execute_a_run_once(live: Scene) -> None:
    run_id = await live.finished()
    live.engine.plans = [PASSES, PASSES]
    ends = await asyncio.gather(*(live.runs().execute(run_id) for _ in range(3)))
    assert sorted(ends) == [DONE, NOT_WAITING, NOT_WAITING]
    assert len(live.engine.specs) == 1
    assert len(await live.rows()) == 1


async def test_somebody_else_took_them_a_moment_ago(
    s: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def too_late(*_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(sandbox_runs, "take_tests", too_late)
    assert await s.runs().execute(await s.finished()) == NOT_WAITING
    assert s.s.github.calls == ["token", "visibility"] and s.engine.specs == []


async def test_one_at_a_time(s: Scene) -> None:
    run_id = await s.finished()
    s.engine.plans = [PASSES]
    runs, answers = s.runs(), []

    async def meanwhile() -> None:
        answers.append(await runs.execute(run_id))

    s.engine.pauses["start"] = meanwhile
    assert await runs.execute(run_id) == DONE
    assert answers == [BUSY]


async def test_a_stop_in_the_middle(live: Scene) -> None:
    run_id = await live.finished(TOTAL_TEST, CART_TEST)
    live.engine.plans = [PASSES, HANGS]
    waiting = asyncio.Event()
    runs = live.runs()
    job = asyncio.create_task(runs.execute(run_id))

    async def reached() -> None:
        if len(live.engine.specs) == 2:
            waiting.set()

    live.engine.pauses["state"] = reached
    await asyncio.wait_for(waiting.wait(), 10)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job

    assert await live.ends() == [(1, "interrupted", None)] * 2
    assert live.nothing_is_left()
    # Not again.
    assert await runs.next_waiting() is None
    assert await runs.execute(run_id) == NOT_WAITING


async def test_a_stop_while_the_end_is_written(
    live: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await live.finished()
    writing, go = asyncio.Event(), asyncio.Event()
    real = store.interrupt_run

    async def slow(*args: Any) -> int:
        writing.set()
        await go.wait()
        return await real(*args)

    monkeypatch.setattr(sandbox_runs, "interrupt_run", slow)
    monkeypatch.setattr(sandbox_runs, "_ready", _explode)
    job = asyncio.create_task(live.runs().execute(run_id))
    await asyncio.wait_for(writing.wait(), 10)
    job.cancel()
    await asyncio.sleep(0)
    go.set()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert await live.ends() == [(1, "interrupted", None)]


def _explode(*_: Any) -> Any:
    raise RuntimeError(MARK)


async def test_an_error_is_an_interruption(
    s: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox_runs, "_ready", _explode)
    with capture_logs() as logs:
        assert await s.runs().execute(await s.finished()) == INTERRUPTED
    assert await s.ends() == [(1, "interrupted", None)]
    assert MARK not in str(logs) and "RuntimeError" in str(logs)


async def test_everything_together_has_a_time_limit(live: Scene) -> None:
    """With connections of its own, as in the worker: the limit may also hit a question
    to the database, and that ends its connection."""
    live.engine.plans = [HANGS]
    runs = live.runs(timeout=timedelta(seconds=0.5))
    assert await runs.execute(await live.finished()) == INTERRUPTED
    assert live.nothing_is_left()
    assert await live.ends() == [(1, "interrupted", None)]
    for bad in (timedelta(0), EXECUTION_TIMEOUT + timedelta(seconds=1)):
        with pytest.raises(ValueError, match="taken for stuck"):
            live.runs(timeout=bad)


async def test_the_time_limit_hits_a_question_to_the_database(
    live: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = live.runs(timeout=timedelta(seconds=0.5))
    asked = 0

    async def slow(run: object) -> bool:
        nonlocal asked
        asked += 1
        if asked == 1:
            # Before the run is taken. The limit begins after that.
            return True
        async with live.s.t.world.factory() as session:
            await session.execute(text("SELECT pg_sleep(20)"))
        return True

    monkeypatch.setattr(runs, "_still_allowed", slow)
    assert await runs.execute(await live.finished()) == INTERRUPTED
    assert asked == 2
    # What happened is stored all the same, and the next one can work.
    assert await live.ends() == [(1, "interrupted", None)]
    assert live.nothing_is_left()


async def test_a_crash_is_found_later(live: Scene) -> None:
    """Killed in the middle: the rows are all that is left."""
    run_id = await live.finished(TOTAL_TEST, CART_TEST)
    async with live.s.t.world.factory() as session, session.begin():
        assert len(await store.take_tests(session, TEST, run_id)) == 2
    runs = live.runs()
    assert await runs.next_waiting() is None
    assert await runs.tidy() is True
    assert await live.ends() == [(1, "started", None)] * 2

    await _age(live, STUCK_AFTER)
    with capture_logs() as logs:
        assert await runs.tidy() is True

    assert await live.ends() == [(1, "interrupted", None)] * 2
    assert [line["executions"] for line in logs] == [2]
    assert await runs.next_waiting() is None
    assert live.engine.specs == []


async def _age(s: Scene, by: timedelta) -> None:
    await s.s.sql(
        "UPDATE sandbox_executions SET created_at = created_at - "
        "make_interval(secs => :s)",
        s=by.total_seconds() + 60,
    )


@pytest.mark.parametrize("step", ["files", "results"])
async def test_closed_by_the_sweep_while_it_worked(s: Scene, step: str) -> None:
    run_id = await s.finished(TOTAL_TEST, CART_TEST)
    runs = s.runs()

    async def sweep() -> None:
        await _age(s, STUCK_AFTER)
        await runs.tidy()

    if step == "files":

        async def gone() -> None:
            await sweep()
            raise GitHubUnavailableError("down")

        s.s.github.during["requirements.txt"] = gone
    else:
        s.engine.plans = [PASSES, PASSES]
        s.engine.pauses["output"] = sweep
    assert await runs.execute(run_id) == TAKEN_OVER
    assert await s.ends() == [(1, "interrupted", None)] * 2


# --- GitHub ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error, forgotten",
    [(GitHubUnavailableError, 0), (GitHubAppAuthenticationError, 1)],
)
@pytest.mark.parametrize("cache_is_down", [False, True])
async def test_github_does_not_give_the_files(
    s: Scene, error: type[Exception], forgotten: int, cache_is_down: bool
) -> None:
    async def fail() -> None:
        raise error("down")

    if cache_is_down:

        async def down(_: int) -> int:
            raise OSError(MARK)

        s.s.auth.invalidate_installation = down  # type: ignore[assignment]
    s.s.github.during["shop/prices.py"] = fail
    with capture_logs() as logs:
        assert await s.runs().execute(await s.finished()) == NO_SOURCE
    assert await s.ends() == [(1, "discarded", "no_source")]
    assert s.engine.specs == []
    assert MARK not in str(logs)
    if not cache_is_down:
        assert len(s.s.auth.invalidated) == forgotten


async def test_no_more_requests_than_a_limit(
    s: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox_runs, "MAX_READS", 2)
    s.engine.plans = [PASSES]
    with capture_logs() as logs:
        assert await s.runs().execute(await s.finished()) == DONE
    assert [
        path for path in s.s.github.calls if path not in ("token", "visibility")
    ] == [
        "requirements.txt",
        "shop/prices.py",
    ]
    assert "sandbox_source_cut" in str(logs)


def test_where_an_import_can_be() -> None:
    code = (
        "import os, shop.a\n"
        "from shop.b import c\n"
        "from . import d\n"
        "from ..e import f\n"
        "from ....far import g\n"
        "import requests\n"
        "x = 1\n"
    )
    found = sandbox_runs._imported("src/shop/in/x.py", "src", code, {"requests"})
    assert [first for first, _ in found] == [
        "src/shop/a.py",
        "src/shop/b.py",
        "src/shop/b/c.py",
        "src/shop/in/d.py",
        "src/shop/e.py",
        "src/shop/e/f.py",
    ]
    assert found[0][1] == "src/shop/a/__init__.py"
    assert sandbox_runs._imported("a.py", "", "def (", set()) == []
    assert sandbox_runs._packages_above("src/a/b/c.py", "src") == [
        "src/a/__init__.py",
        "src/a/b/__init__.py",
    ]
    assert sandbox_runs._packages_above("c.py", "") == []


@pytest.mark.parametrize("name", ENDS)
async def test_it_ends_while_a_container_runs(
    s: Scene, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Long before its time is over, and nothing of it is kept."""
    monkeypatch.setattr(runner, "ASK_AGAIN_SECONDS", 0.0)
    run_id = await s.finished(TOTAL_TEST, CART_TEST)
    s.engine.plans = [HANGS]
    s.engine.pauses["start"] = lambda: ENDS[name](s)

    async with asyncio.timeout(20):
        assert await s.runs().execute(run_id) == NOT_ALLOWED

    assert len(s.engine.specs) == 1 and "output" not in s.engine.asked
    assert s.model.requests == []
    assert await s.ends() == [(1, "discarded", "not_allowed")] * 2
    assert {(row.output, row.duration_ms) for row in await s.rows()} == {(None, None)}
    assert s.nothing_is_left()


# --- Docker ---------------------------------------------------------------------------


async def test_without_docker_nothing_is_taken_and_it_is_tried_again(s: Scene) -> None:
    run_id = await s.finished()
    s.connects = [EngineProblem.UNREACHABLE, EngineProblem.UNREACHABLE]
    s.engine.plans = [PASSES]
    runs = s.runs()
    with capture_logs() as logs:
        assert await runs.tidy() is False
        assert await runs.execute(run_id) == NO_DOCKER
    assert [(line["event"], line["problem"]) for line in logs] == [
        ("sandbox_docker_missing", "unreachable")
    ] * 2
    assert await s.rows() == [] and await runs.next_waiting() == run_id
    assert s.s.github.calls == []
    # It is back.
    assert await runs.execute(run_id) == DONE


async def test_docker_that_went_away_is_noticed(s: Scene) -> None:
    runs = s.runs()
    assert await runs.tidy() is True
    s.engine.errors["find"] = EngineProblem.UNREACHABLE
    assert await runs.tidy() is False
    s.engine.errors.clear()

    # Between the question and the sweep.
    async def fails_the_second_time() -> None:
        if s.engine.asked.count("find") % 2 == 1:
            s.engine.errors["find"] = EngineProblem.UNREACHABLE

    s.engine.asked.clear()
    s.engine.asked.append("find")
    s.engine.pauses["find"] = fails_the_second_time
    assert await runs.tidy() is False


@pytest.mark.parametrize("need", Need)
async def test_without_all_it_needs_nothing_is_taken(s: Scene, need: Need) -> None:
    run_id = await s.finished()
    s.engine.lacks = (need,)
    s.engine.plans = [PASSES]
    runs = s.runs()
    with capture_logs() as logs:
        assert await runs.tidy() is False
    assert logs == [
        {"event": "sandbox_incomplete", "log_level": "error", "missing": [need.value]}
    ]
    assert await runs.execute(run_id) == NO_DOCKER
    assert (
        s.engine.needed
        == [
            {
                "image": "codesage_sandbox:local",
                "network": "codesage_sandbox_egress",
                "runtime": "runc",
            }
        ]
        * 2
    )
    # Nothing is used up.
    assert await s.rows() == [] and s.engine.specs == []
    assert s.s.github.calls == [] and s.model.requests == []
    s.engine.lacks = ()
    assert await runs.tidy() is True
    assert await runs.next_waiting() == run_id
    assert await runs.execute(run_id) == DONE


async def test_if_docker_does_not_say_what_is_there_nothing_is_taken(s: Scene) -> None:
    run_id = await s.finished()
    s.engine.errors["missing"] = EngineProblem.REFUSED
    with capture_logs() as logs:
        assert await s.runs().tidy() is False
        assert await s.runs().execute(run_id) == NO_DOCKER
    assert [(line["event"], line["problem"]) for line in logs] == [
        ("sandbox_docker_missing", "refused")
    ] * 2
    assert await s.rows() == []


async def test_what_is_left_over_is_removed_without_all_of_it(s: Scene) -> None:
    old = datetime(2026, 1, 1, tzinfo=UTC)
    s.engine.lacks = (Need.IMAGE,)
    s.engine.found = [Found("id", ("codesage_sandbox_x",), {LABEL: "true"}, old)]
    assert await s.runs().tidy() is False
    assert "remove" in s.engine.asked


async def test_docker_fails_in_the_middle(s: Scene) -> None:
    s.engine.errors["start"] = EngineProblem.NO_IMAGE
    assert await s.runs().execute(await s.finished(TOTAL_TEST, CART_TEST)) == DONE
    assert await s.ends() == [(1, "discarded", "engine_failed")] * 2
    # The second one would have ended in the same way.
    assert len(s.engine.specs) == 1


async def test_containers_and_folders_of_a_crash_are_removed(
    s: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    old, new = s.work_root / "codesage_sandbox_a", s.work_root / "codesage_sandbox_b"
    for folder in (old, new):
        folder.mkdir()
    long_ago = datetime.now(UTC) - STUCK_AFTER - timedelta(minutes=1)
    os.utime(old, (long_ago.timestamp(),) * 2)
    s.engine.found = [
        Found("x", ("codesage_sandbox_test_1",), {LABEL: "true"}, LONG_AGO)
    ]
    with capture_logs() as logs:
        assert await s.runs().tidy() is True
    assert [(line["folders"], line["containers"]) for line in logs] == [(1, 1)]
    assert not old.exists() and new.exists()
    assert await sandbox_runs._nothing(1) is False


# --- What is kept, and for how long ---------------------------------------------------


async def test_what_quotes_the_code_is_gone_after_30_days(s: Scene) -> None:
    for number in (7, 8):
        s.engine.plans = [FAILS, FAILS]
        s.model.answers = [answer(REPAIRED)]
        await s.runs().execute(await s.finished(number=number))
    before = await s.rows()
    await s.s.sql(
        "UPDATE sandbox_executions SET created_at = now() - interval '30 days 1 minute'"
        " WHERE review_run_id = :id",
        id=before[0].review_run_id,
    )
    retention = RetentionService(s.s.t.world.factory)

    assert await retention.purge() == 2
    assert await retention.purge() == 0

    after = await s.rows()
    for row, was in zip(after[:2], before[:2], strict=True):
        assert (row.output, row.code) == (None, None)
        assert row.purged_at is not None
        assert (row.output_sha256, row.code_sha256, row.outcome) == (
            was.output_sha256,
            was.code_sha256,
            was.outcome,
        )
    assert after[2:] == before[2:]


GOOD = Attempt(1, 1, SandboxOutcome.DISCARDED, SandboxReason.TEST_BROKEN)


@pytest.mark.parametrize(
    "changes",
    [
        {"attempt": 3, "code": "x"},
        {"attempt": 2},
        {"code": "x"},
        {"outcome": SandboxOutcome.STARTED},
        {"outcome": SandboxOutcome.INTERRUPTED},
        {"output": ""},
        {"output": "x" * (MAX_OUTPUT + 1)},
        {"output": "\x00"},
        {"attempt": 2, "code": "x" * (MAX_TEST_CODE + 1)},
        {"attempt": 2, "code": "\ud800"},
    ],
)
async def test_what_cannot_be_stored_is_refused_without_quoting_it(
    s: Scene, changes: dict[str, Any]
) -> None:
    async with s.s.t.world.factory() as session:
        with pytest.raises(InvalidRecordError) as caught:
            await store.finish_attempts(session, TEST, 1, [replace(GOOD, **changes)])
    assert str(caught.value).endswith("cannot be stored")


@pytest.mark.parametrize(
    "change, name",
    [
        ("attempt = 3", "attempt_in_range"),
        ("outcome = 'great'", "outcome_known"),
        ("reason = 'why'", "reason_known"),
        ("reason = NULL", "an_end_has_a_reason"),
        ("outcome = 'started'", "an_end_has_a_reason"),
        ("reason = 'passed'", "kept_has_passed"),
        ("outcome = 'kept'", "kept_has_passed"),
        ("finished_at = NULL", "finished_or_started"),
        ("outcome = 'repaired', attempt = 2, code = 'x'", "repaired_once"),
        ("outcome = 'regression_candidate'", "a_candidate_has_evidence"),
        ("limit_hit = 'money'", "limit_known"),
        ("duration_ms = -1", "durations_not_negative"),
        ("install_ms = -1", "durations_not_negative"),
        ("code_sha256 = 'x'", "code_is_sha256"),
        ("source_sha256 = 'x'", "source_is_sha256"),
        ("output = 'x', output_sha256 = 'x'", "output_is_sha256"),
        ("output = '', output_sha256 = code_sha256", "output_length"),
        ("attempt = 2, code = ''", "code_length"),
        ("output = 'x'", "texts_or_purged"),
        ("code = 'x'", "texts_or_purged"),
        ("attempt = 2", "texts_or_purged"),
        (
            "purged_at = now(), output = 'x', output_sha256 = code_sha256",
            "texts_or_purged",
        ),
    ],
)
async def test_the_database_insists(s: Scene, change: str, name: str) -> None:
    s.engine.errors["create"] = EngineProblem.REFUSED
    await s.runs().execute(await s.finished())
    with pytest.raises(IntegrityError, match=f"ck_sandbox_executions_{name}"):
        await s.s.sql(f"UPDATE sandbox_executions SET {change}")  # noqa: S608


def test_the_words_and_numbers_are_the_same_everywhere() -> None:
    assert {*SandboxReason} == {*Reason} | {"no_source"}
    assert {*Verdict} < {*SandboxOutcome}
    checks = {
        str(one.name): str(getattr(one, "sqltext", ""))
        for one in Base.metadata.tables[SandboxExecution.__tablename__].constraints
    }
    for name, words in (
        ("reason_known", SandboxReason),
        ("outcome_known", SandboxOutcome),
        ("limit_known", SandboxLimit),
    ):
        text_of = checks[f"ck_sandbox_executions_{name}"]
        assert all(f"'{word.value}'" in text_of for word in words)
        assert text_of.count("'") == 2 * len(words)
    assert str(MAX_OUTPUT) in checks["ck_sandbox_executions_output_length"]
    assert str(MAX_TEST_CODE) in checks["ck_sandbox_executions_code_length"]


@pytest.mark.parametrize("ctx", [None, UserContext(1), object()])
async def test_it_is_for_the_system_only(ctx: Any) -> None:
    nobody: Any = None
    for call in (
        store.runs_with_tests(nobody, ctx, finished_since=LONG_AGO),
        store.take_tests(nobody, ctx, 1),
        store.finish_attempts(nobody, ctx, 1, []),
        store.interrupt_run(nobody, ctx, 1),
        store.interrupt_overdue(nobody, ctx, before=LONG_AGO),
        store.purge_sandbox_texts(nobody, ctx, before=LONG_AGO),
    ):
        with pytest.raises(TypeError, match="SystemContext"):
            await call


async def test_the_migration_goes_down_and_up_but_not_over_rows(
    live: Scene, db_engine: AsyncEngine
) -> None:
    run_id = await live.finished()
    async with live.s.t.world.factory() as session, session.begin():
        await store.take_tests(session, TEST, run_id)
    with pytest.raises(IntegrityError, match="0018 has to stay"):
        await downgrade_test_database(db_engine, "0017")
    await live.s.sql("DELETE FROM review_runs")
    assert await live.rows() == []

    async def tables() -> set[str]:
        async with db_engine.connect() as connection:
            return set(
                await connection.run_sync(lambda c: inspect(c).get_table_names())
            )

    try:
        await downgrade_test_database(db_engine, "0017")
        assert await tables() == {"alembic_version", *APP_TABLES} - {
            "sandbox_executions"
        }
    finally:
        await upgrade_test_database(db_engine)
    assert "sandbox_executions" in await tables()
