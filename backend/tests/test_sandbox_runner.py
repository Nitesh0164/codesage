"""One container: asked for before, ended in time, and always removed."""

import asyncio
import io
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from app.core.logging import configure_logging
from app.sandbox import runner as runner_module
from app.sandbox.engine import EngineProblem, Found
from app.sandbox.runner import LEFTOVER_AGE, REMOVE_ATTEMPTS, End, Ran, Runner, new_name
from app.sandbox.specs import LABEL, ContainerSpec, SandboxConfig, install_spec
from support.sandbox import FakeEngine, Plan


async def yes(repository_id: int) -> bool:
    return repository_id == 5


def spec(seconds: float = 5.0) -> ContainerSpec:
    made = install_spec(
        SandboxConfig(runtime="runc"),
        name=new_name("install"),
        run_id=1,
        requirements=Path("nowhere"),
        wheels=Path("nowhere"),
    )
    return replace(made, seconds=seconds)


def runner(engine: FakeEngine, may: Any = yes) -> Runner:
    return Runner(engine, may, poll_seconds=0.001)


async def test_from_the_beginning_to_the_end() -> None:
    engine = FakeEngine([Plan(3, b"out", b"err")])
    ran = await runner(engine).run(spec(), 5)
    assert ran == Ran(End.FINISHED, 3, b"out", b"err")
    assert engine.asked == ["create", "start", "state", "output", "remove"]
    assert engine.containers == {}
    assert "out" not in repr(ran)


@pytest.mark.parametrize("answer", [False, None, 1, "yes"])
async def test_only_a_plain_yes_is_one(answer: Any) -> None:
    async def may(repository_id: int) -> Any:
        return answer

    engine = FakeEngine()
    assert (await runner(engine, may).run(spec(), 5)).end is End.NOT_ALLOWED
    assert engine.asked == []


async def test_if_nobody_can_say_there_is_no_container() -> None:
    async def may(repository_id: int) -> bool:
        raise ConnectionError

    engine = FakeEngine()
    with pytest.raises(ConnectionError):
        await runner(engine, may).run(spec(), 5)
    assert engine.asked == []


async def test_what_never_ends_is_ended() -> None:
    engine = FakeEngine([Plan(never_ends=True)])
    ran = await runner(engine).run(spec(seconds=0.05), 5)
    assert ran.end is End.TIMED_OUT
    assert "output" not in engine.asked
    assert engine.containers == {}


@pytest.fixture
def asks_all_the_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner_module, "ASK_AGAIN_SECONDS", 0.0)


class Answers:
    """Each in turn, and then the last one for ever."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.asked = 0

    async def __call__(self, repository_id: int) -> Any:
        assert repository_id == 5
        self.asked += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.mark.usefixtures("asks_all_the_time")
@pytest.mark.parametrize("no", [False, None, 1, ConnectionError("text of a stranger")])
async def test_a_permission_that_ends_ends_the_container(no: Any) -> None:
    engine = FakeEngine([Plan(stdout=b"said", never_ends=True)])
    may = Answers(True, True, True, no)
    started = time.monotonic()
    with capture_logs() as logs:
        ran = await runner(engine, may).run(spec(seconds=30), 5)
    assert ran == Ran(End.NOT_ALLOWED)
    assert time.monotonic() - started < 10
    assert may.asked == 4
    # Nobody reads what it has said.
    assert "output" not in engine.asked
    assert engine.asked[-1] == "remove" and engine.containers == {}
    assert ("sandbox_permission_unknown" in str(logs)) is isinstance(no, Exception)
    assert "stranger" not in str(logs)


@pytest.mark.usefixtures("asks_all_the_time")
async def test_no_answer_in_time_is_a_no(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner_module, "ANSWER_SECONDS", 0.01)
    first = [True]

    async def may(repository_id: int) -> bool:
        if first:
            return first.pop()
        await asyncio.Event().wait()
        raise AssertionError

    engine = FakeEngine([Plan(never_ends=True)])
    ran = await runner(engine, may).run(spec(seconds=30), 5)
    assert ran.end is End.NOT_ALLOWED
    assert engine.containers == {}


@pytest.mark.usefixtures("asks_all_the_time")
async def test_asking_does_not_make_the_time_longer() -> None:
    engine = FakeEngine([Plan(never_ends=True)])
    may = Answers(True)
    ran = await runner(engine, may).run(spec(seconds=0.05), 5)
    assert ran.end is End.TIMED_OUT
    assert may.asked > 1
    assert engine.containers == {}


async def test_it_is_asked_every_few_seconds_and_not_all_the_time() -> None:
    may = Answers(True)
    engine = FakeEngine([Plan(never_ends=True)])
    await runner(engine, may).run(spec(seconds=0.05), 5)
    assert may.asked == 1
    assert runner_module.ASK_AGAIN_SECONDS == 5


@pytest.mark.parametrize(
    ("exit_code", "end"), [(137, End.OUT_OF_MEMORY), (0, End.FINISHED)]
)
async def test_out_of_memory(exit_code: int, end: End) -> None:
    """If only a child of it was ended, and it went on, the result counts."""
    engine = FakeEngine([Plan(exit_code, out_of_memory=True)])
    assert (await runner(engine).run(spec(), 5)).end is end


@pytest.mark.parametrize("question", ["create", "start", "state", "output"])
async def test_an_error_of_docker_leaves_nothing_behind(question: str) -> None:
    engine = FakeEngine(errors={question: EngineProblem.REFUSED})
    ran = await runner(engine).run(spec(), 5)
    assert ran == Ran(End.ENGINE_FAILED, problem=EngineProblem.REFUSED)
    assert engine.asked[-1] == "remove"
    assert engine.containers == {}


@pytest.mark.parametrize("question", ["create", "start", "state", "output", "remove"])
@pytest.mark.parametrize("times", [1, 3])
async def test_cancelled_at_any_point_it_is_still_removed(
    question: str, times: int
) -> None:
    reached, go_on = asyncio.Event(), asyncio.Event()

    async def pause() -> None:
        reached.set()
        await go_on.wait()

    engine = FakeEngine(pauses={question: pause})
    task = asyncio.create_task(runner(engine).run(spec(), 5))
    await reached.wait()
    for _ in range(times):
        task.cancel()
        await asyncio.sleep(0)
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert engine.asked[-1] == "remove"
    assert engine.containers == {}


async def test_cancelled_while_something_goes_wrong() -> None:
    reached, go_on = asyncio.Event(), asyncio.Event()

    async def pause() -> None:
        reached.set()
        await go_on.wait()

    engine = FakeEngine(
        pauses={"create": pause}, errors={"create": EngineProblem.REFUSED}
    )
    task = asyncio.create_task(runner(engine).run(spec(), 5))
    await reached.wait()
    task.cancel()
    await asyncio.sleep(0)
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert engine.containers == {}


async def test_what_cannot_be_removed_is_reported() -> None:
    lines = io.StringIO()
    configure_logging("INFO", "json", stream=lines)
    engine = FakeEngine(
        [Plan(0, b"text of a stranger")], errors={"remove": EngineProblem.UNREACHABLE}
    )
    assert (await runner(engine).run(spec(), 5)).end is End.FINISHED
    assert engine.asked.count("remove") == REMOVE_ATTEMPTS
    assert "sandbox_not_removed" in lines.getvalue()
    assert "stranger" not in lines.getvalue()


NOW = datetime(2027, 1, 1, tzinfo=UTC)
OLD = NOW - LEFTOVER_AGE - timedelta(seconds=1)


def leftover(**changes: Any) -> Found:
    found = Found("id", ("codesage_sandbox_test_1",), {LABEL: "true"}, OLD)
    return replace(found, **changes)


@pytest.mark.parametrize(
    ("found", "removed"),
    [
        (leftover(), 1),
        (leftover(created_at=NOW - LEFTOVER_AGE), 0),
        (leftover(names=("somebody_db",)), 0),
        (leftover(names=("x_codesage_sandbox_",)), 0),
        (leftover(names=()), 0),
        (leftover(labels={}), 0),
        (leftover(labels={LABEL: "false"}), 0),
    ],
)
async def test_the_sweep_takes_only_what_is_ours_and_old(
    found: Found, removed: int
) -> None:
    engine = FakeEngine(found=[found])
    assert await runner(engine).sweep(now=NOW) == removed
    assert engine.asked.count("remove") == removed


async def test_the_sweep_goes_on_after_an_error() -> None:
    engine = FakeEngine(
        found=[leftover(), leftover()], errors={"remove": EngineProblem.REFUSED}
    )
    assert await runner(engine).sweep() == 0
    assert engine.asked.count("remove") == 2


def test_two_names_are_never_the_same() -> None:
    make: Callable[[], str] = lambda: new_name("test")  # noqa: E731
    assert len({make() for _ in range(100)}) == 100
