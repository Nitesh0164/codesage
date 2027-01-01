"""Writing tests after a review (``app.services.test_writing``). No model is asked."""

import asyncio
import json
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import text
from structlog.testing import capture_logs

from app.core.config import Settings
from app.llm.types import LlmAnswer, LlmFailure, LlmRefusal, LlmRequest, LlmResult
from app.models import LlmOutcome, LlmTask, NoTestReason
from app.repositories.findings import Stored
from app.repositories.generated_tests import NewTest
from app.repositories.review_runs import may_process_run
from app.repositories.run_processing import RunTarget, start_run
from app.repositories.usage_ledger import RunTokens
from app.review.agent import Limits
from app.review.context import FileContext, build_context
from app.review.diff import ChangedFile, parse_file
from app.services import test_writing
from app.services.pull_reader import PreparedFile, PreparedReview
from app.services.reviewer import run_limits
from app.testgen.targets import StyleHints, style_hints
from support.accounts import SessionFactory
from support.runs import TEST, pull, run_scene

SettingsFactory = Callable[..., Settings]
LEAK = "leak-marker-77ab"
# DUMMY, TEST-ONLY VALUE - not a secret. Put together so that no scanner takes it for
# a real one.
PLANTED = "ghp" + "_" + "aB3dE6gH9j" * 4
LEFT = Limits(
    max_steps=5,
    input_per_call=12_000,
    input_per_run=60_000,
    output_per_call=2_000,
    output_per_run=10_000,
)
SOURCE = f"""\
class Shop:
    def buy(self):
        a = 1
        b = 2
        return a + b  # {LEAK}


@cache
def sell(x):
    y = x
    return y


async def give(x):
    return x
"""


def file(source: str = SOURCE, path: str = "src/app/a.py") -> PreparedFile:
    lines = source.split("\n")[:-1]
    patch = f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join("+" + line for line in lines)
    change = parse_file(path=path, status="added", patch=patch)
    assert isinstance(change, ChangedFile)
    context = build_context(change, source, max_bytes=100_000)
    assert isinstance(context, FileContext)
    return PreparedFile(change, source, context)


def prepared(*files: PreparedFile, run_id: int = 9) -> PreparedReview:
    target = RunTarget(run_id, 7, 1, 701, 4242, 12)
    return PreparedReview(target, pull(), files, {})


def code(name: str, extra: str = "") -> str:
    return f"from app.a import {name}\n\n\ndef test_it():\n    assert {name}{extra}\n"


def answer(written: str | None, **changes: Any) -> LlmAnswer:
    values: dict[str, Any] = {
        "text": json.dumps({"code": written}),
        "truncated": False,
        "simulated": False,
    }
    return LlmAnswer(**(values | changes))


class World:
    """Answers one after the other, and keeps what is asked and stored."""

    def __init__(self) -> None:
        self.script: list[LlmResult | Exception] = []
        self.sent: list[LlmRequest] = []
        self.events: list[str] = []
        self.allowed: list[bool | Exception] = []
        self.stored: list[NewTest] | None = None
        self.outcome: Stored | Exception = Stored.STORED
        self.slow = False

    async def ask(self, request: LlmRequest) -> LlmResult:
        self.events.append("ask")
        self.sent.append(request)
        if self.slow:
            await asyncio.sleep(60)
        result = self.script.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def still_allowed(self) -> bool:
        self.events.append("allowed?")
        result = self.allowed.pop(0) if self.allowed else True
        if isinstance(result, Exception):
            raise result
        return result

    @asynccontextmanager
    async def session(self) -> Any:
        yield self

    begin = session

    async def add_tests(self, _session: Any, ctx: Any, run_id: int, rows: Any) -> Any:
        assert (ctx, run_id) == (test_writing.WRITING, 9)
        self.events.append("store")
        self.stored = list(rows)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    async def write(self, *files: PreparedFile, **changes: Any) -> int:
        factory: Any = self.session
        return await test_writing.write_tests(
            factory,
            prepared(*(files or (file(),))),
            self.ask,
            **{"left": LEFT, "still_allowed": self.still_allowed, **changes},
        )

    def reasons(self) -> list[tuple[str | None, int]]:
        return [
            (None if row.reason is None else row.reason.value, row.attempts)
            for row in self.stored or []
        ]


@pytest.fixture
def w(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()
    monkeypatch.setattr(test_writing, "add_tests", world.add_tests)
    return world


@pytest.fixture(autouse=True)
def logs() -> Iterator[list[Any]]:
    """In no test may a log line hold code."""
    with capture_logs() as lines:
        yield lines
    assert LEAK not in str(lines)
    assert PLANTED not in str(lines)


# --- What is written ------------------------------------------------------------------


async def test_every_function_is_asked_for_and_stored(
    w: World, logs: list[Any]
) -> None:
    rejected = f"import os  # {LEAK}\n\n\ndef test_it():\n    assert os\n"
    w.script = [answer(code("Shop")), answer(rejected), answer(None)]

    assert await w.write(hints=StyleHints(("Tests are short.",))) == 1

    # Permission before each one, and before it is stored.
    assert w.events == ["allowed?", "ask"] * 3 + ["allowed?", "store"]
    assert w.stored == [
        NewTest("src/app/a.py", "Shop.buy", 2, 1, code=code("Shop")),
        NewTest("src/app/a.py", "sell", 9, 1, reason=NoTestReason.REJECTED),
        NewTest("src/app/a.py", "give", 14, 1, reason=NoTestReason.DECLINED),
    ]
    for request in w.sent:
        assert (request.repository_id, request.review_run_id) == (7, 9)
        assert request.task is LlmTask.TESTS
        assert "Tests are short." in request.content
    assert logs == [
        {
            "event": "tests_written",
            "log_level": "info",
            "review_run_id": 9,
            "outcome": "stored",
            "targets": 3,
            "generated": 1,
            "not_generated": {"declined": 1, "rejected": 1},
            "rejected": {"import": 1},
        }
    ]


async def test_what_looks_like_a_secret_is_stored_without_it(w: World) -> None:
    w.script = [answer(code("f", f"('{PLANTED}')"))]

    assert await w.write(file("def f(x):\n    return x\n")) == 1

    (row,) = w.stored or []
    assert row.code is not None
    assert PLANTED not in row.code
    assert "[REDACTED:" in row.code


async def test_no_function_no_question(w: World, logs: list[Any]) -> None:
    assert await w.write(file("LIMIT = 1\n")) == 0
    assert (w.events, logs) == ([], [])


async def test_the_line_is_that_of_the_definition_that_counts(w: World) -> None:
    source = (
        "class A:\n    def f(self):\n        return 1\n"
        "def f():\n    return 1\n"
        "def f():\n    return 2\n"
    )
    w.script = [answer(None), answer(None)]
    await w.write(file(source))
    assert [(row.name, row.line) for row in w.stored or []] == [("A.f", 2), ("f", 6)]


# --- When it ends early ---------------------------------------------------------------


async def test_only_what_the_review_left_is_used(w: World) -> None:
    w.script = [answer(code("Shop"))]
    left = Limits(1, 12_000, 60_000, 2_000, 10_000)
    assert await w.write(left=left) == 1
    assert w.reasons() == [(None, 1), ("no_room", 0), ("no_room", 0)]


async def _by_the_worker(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    used: RunTokens,
    *files: PreparedFile,
) -> dict[str, Any]:
    """What ``AiTestWriter`` hands to ``write_tests``."""
    given: dict[str, Any] = {}

    async def tokens(_session: Any, ctx: Any, run_id: int) -> RunTokens:
        assert (ctx, run_id) == (test_writing.WRITING, 9)
        return used

    async def write(_sessions: Any, _review: Any, _ask: Any, **values: Any) -> int:
        given.update(values)
        return 3

    monkeypatch.setattr(test_writing, "tokens_of_run", tokens)
    monkeypatch.setattr(test_writing, "write_tests", write)
    world = World()
    factory: Any = world.session
    client: Any = world
    writer = test_writing.AiTestWriter(factory, client, settings)
    review = prepared(*files)
    written = await writer.write(
        review, still_allowed=world.still_allowed, seconds=1_000
    )
    assert written == 3
    return given


async def test_left_is_what_the_database_says(
    monkeypatch: pytest.MonkeyPatch, make_settings: SettingsFactory
) -> None:
    settings = make_settings()
    full = run_limits(settings)
    given = await _by_the_worker(monkeypatch, settings, RunTokens(1_000, 200), file())
    assert given["left"] == replace(
        full,
        input_per_run=full.input_per_run - 1_000,
        output_per_run=full.output_per_run - 200,
    )
    # Never longer than that, however much time the run has.
    assert given["seconds"] == test_writing.WRITING_SECONDS
    # More than there is: nothing is left, and not less than nothing.
    given = await _by_the_worker(monkeypatch, settings, RunTokens(10**9, 10**9))
    assert (given["left"].input_per_run, given["left"].output_per_run) == (0, 0)


async def test_the_style_is_that_of_the_changed_tests(
    monkeypatch: pytest.MonkeyPatch, make_settings: SettingsFactory
) -> None:
    source = "import pytest\n\n\nasync def test_a():\n    assert 1\n"
    nothing = RunTokens(0, 0)
    settings = make_settings()
    given = await _by_the_worker(
        monkeypatch, settings, nothing, file(), file(source, "tests/test_a.py")
    )
    assert given["hints"] == style_hints({"tests/test_a.py": source})
    given = await _by_the_worker(
        monkeypatch, settings, nothing, file(source, "src/a.py")
    )
    assert given["hints"] == style_hints({})


@pytest.mark.parametrize(
    ("ending", "attempts"),
    [
        (LlmRefusal.BUDGET, 0),
        (LlmRefusal.RUN_LIMIT, 0),
        (LlmFailure(LlmOutcome.TIMEOUT), 1),
        (RuntimeError(LEAK), 1),
    ],
    ids=["budget", "run limit", "failure", "error"],
)
async def test_what_was_written_before_the_end_is_kept(
    w: World, ending: Any, attempts: int
) -> None:
    w.script = [answer(code("Shop")), ending]
    assert await w.write() == 1
    assert w.reasons() == [(None, 1), ("no_answer", attempts), ("not_asked", 0)]


async def test_the_time_is_for_all_of_them_together(
    w: World, logs: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    w.slow = True
    assert await w.write(seconds=0.05) == 0
    assert w.reasons() == [("no_answer", 1), ("not_asked", 0), ("not_asked", 0)]
    assert logs[0]["error_type"] == "TimeoutError"

    w.events.clear()
    assert await w.write(seconds=0) == 0
    assert w.events == ["allowed?", "store"]
    assert w.reasons() == [("not_asked", 0)] * 3


async def test_a_simulated_answer_is_never_a_test(w: World) -> None:
    w.script = [answer(code("Shop")), answer(code("sell"), simulated=True)]
    assert await w.write() == 0
    # Nor is the real one before it: half of it would look like a whole one.
    assert w.reasons() == [("simulated", 0)] * 3
    assert all(row.code is None for row in w.stored or [])


@pytest.mark.parametrize("when", [0, 1, 3])
async def test_without_permission_nothing_is_stored(
    w: World, logs: list[Any], when: int
) -> None:
    w.script = [answer(code("Shop")), answer(None), answer(None)]
    w.allowed = [*[True] * when, False]
    assert await w.write() == 0
    assert (len(w.sent), w.stored) == (when, None)
    assert [line["event"] for line in logs] == ["test_writing_not_allowed"]


async def test_the_client_says_that_permission_has_ended(w: World) -> None:
    w.script = [answer(code("Shop")), LlmRefusal.NOT_AUTHORIZED]
    assert await w.write() == 0
    assert w.stored is None


@pytest.mark.parametrize("outcome", [Stored.NOT_RUNNING, Stored.ALREADY_THERE])
async def test_a_run_that_takes_none_is_no_error(w: World, outcome: Stored) -> None:
    w.script = [answer(code("Shop")), answer(None), answer(None)]
    w.outcome = outcome
    assert await w.write() == 0


@pytest.mark.parametrize("where", ["question", "database"])
async def test_no_error_gets_out(w: World, logs: list[Any], where: str) -> None:
    w.script = [answer(None)] * 3
    if where == "question":
        w.allowed = [OSError(LEAK)]
    else:
        w.outcome = OSError(LEAK)
    assert await w.write() == 0
    assert logs == [
        {
            "event": "test_writing_failed",
            "log_level": "warning",
            "review_run_id": 9,
            "error_type": "OSError",
        }
    ]


async def test_a_job_that_is_stopped_stops(w: World) -> None:
    w.slow = True
    writing = asyncio.create_task(w.write())
    while not w.sent:
        await asyncio.sleep(0)
    writing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writing
    assert w.stored is None


# --- With the real database -----------------------------------------------------------


@pytest.mark.db
@pytest.mark.parametrize("withdrawn", [False, True])
async def test_into_the_table_and_only_with_consent(
    session_factory: SessionFactory, withdrawn: bool
) -> None:
    runs = await run_scene(session_factory)
    run_id = await runs.run()
    async with session_factory() as session, session.begin():
        target = await start_run(
            session,
            TEST,
            run_id,
            accepted_since=datetime(2020, 1, 1, tzinfo=UTC),
            now=datetime(2026, 1, 1, tzinfo=UTC),
        )
    assert target is not None

    async def still_allowed() -> bool:
        async with session_factory() as session:
            return await may_process_run(
                session,
                TEST,
                run_id=run_id,
                repository_id=target.repository_id,
                current_version="v1",
            )

    async def ask(_request: LlmRequest) -> LlmResult:
        if withdrawn:
            await runs.withdraw()
        return answer(code("f", f"('{PLANTED}')"))

    review = PreparedReview(target, pull(), (file("def f(x):\n    return x\n"),), {})
    stored = await test_writing.write_tests(
        session_factory, review, ask, left=LEFT, still_allowed=still_allowed
    )

    async with session_factory() as session:
        found = (await session.execute(text("SELECT * FROM generated_tests"))).all()
    assert stored == len(found) == (0 if withdrawn else 1)
    assert PLANTED not in str(found)
