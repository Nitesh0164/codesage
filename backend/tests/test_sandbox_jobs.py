"""The worker of the sandbox and its two jobs. Nobody asks Docker here."""

import ast
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from app.core.config import Environment
from app.jobs import sandbox_worker
from app.jobs.queue import (
    REVIEW_QUEUE,
    SANDBOX_JOB_NAME,
    SANDBOX_QUEUE,
    SANDBOX_RECOVERY_JOB_NAME,
    deserialize_job,
    serialize_job,
)
from app.jobs.sandbox import SANDBOX_RUNS, recover_sandbox, run_generated_tests
from app.jobs.sandbox_worker import (
    SANDBOX_TIMEOUT_SECONDS,
    build_sandbox_worker,
    shutdown,
    startup,
)
from app.llm.client import LlmClient, RunStage
from app.sandbox.specs import INSTALL_SECONDS, TEST_SECONDS
from app.services.sandbox_runs import (
    BUSY,
    DONE,
    EXECUTION_TIMEOUT,
    NO_DOCKER,
    STUCK_AFTER,
    SandboxRuns,
)
from app.testgen.targets import MAX_TARGETS

LEAK = "leak-marker-5e1f"
SOURCE = Path(sandbox_worker.__file__).parents[1]


class Redis:
    def __init__(self, fails: bool = False) -> None:
        self.jobs: list[tuple[Any, ...]] = []
        self.fails = fails

    async def enqueue_job(self, name: str, *args: Any, **options: Any) -> object:
        if self.fails:
            raise ConnectionError(LEAK)
        self.jobs.append((name, *args, options))
        return object()


class Runs:
    def __init__(self, end: Any = DONE, tidy: Any = True, waits: Any = 4) -> None:
        self.end, self.tidied, self.waits = end, tidy, waits

    async def execute(self, _: int) -> Any:
        return _give(self.end)

    async def tidy(self) -> Any:
        return _give(self.tidied)

    async def next_waiting(self) -> Any:
        return _give(self.waits)


def _give(answer: Any) -> Any:
    if isinstance(answer, Exception):
        raise answer
    return answer


def _ctx(runs: Any, **redis: bool) -> dict[str, Any]:
    return {"redis": Redis(**redis), SANDBOX_RUNS: runs}


# An id, and nothing else.
NEXT = [
    (
        "run_generated_tests",
        4,
        {"_job_id": "sandbox-run:4", "_queue_name": "codesage:sandbox"},
    )
]


@pytest.mark.parametrize("bad", [None, "1", True, 0, -1, 2**63, 1.0])
async def test_arguments_that_are_not_ours(bad: Any) -> None:
    ctx = _ctx(Runs())
    assert await run_generated_tests(ctx, bad) == "invalid"
    assert ctx["redis"].jobs == []


@pytest.mark.parametrize("end, queued", [(DONE, NEXT), (BUSY, []), (NO_DOCKER, [])])
async def test_afterwards_the_next_one_is_queued(end: str, queued: Any) -> None:
    ctx = _ctx(Runs(end))
    assert await run_generated_tests(ctx, 1) == end
    assert ctx["redis"].jobs == queued


async def test_the_sweep() -> None:
    ctx = _ctx(Runs())
    assert await recover_sandbox(ctx) == "queued=1"
    assert ctx["redis"].jobs == NEXT
    ctx = _ctx(Runs(waits=None))
    assert await recover_sandbox(ctx) == "queued=0"
    ctx = _ctx(Runs(tidy=False))
    assert await recover_sandbox(ctx) == NO_DOCKER
    assert ctx["redis"].jobs == []


async def test_without_the_github_app_nothing_is_done() -> None:
    assert await run_generated_tests(_ctx(None), 1) == "not_configured"
    assert await recover_sandbox(_ctx(None)) == "not_configured"


async def test_no_error_gets_out_or_into_the_log() -> None:
    down = ConnectionError(LEAK)
    with capture_logs() as logs:
        assert await run_generated_tests(_ctx(Runs(down)), 1) == "error"
        assert await run_generated_tests(_ctx(Runs(waits=down)), 1) == DONE
        assert await recover_sandbox(_ctx(Runs(tidy=down))) == "error"
        assert await recover_sandbox(_ctx(Runs(), fails=True)) == "queued=0"
    assert [line["event"] for line in logs] == [
        "sandbox_job_error",
        "sandbox_queue_error",
        "sandbox_recovery_error",
        "sandbox_queue_error",
    ]
    assert LEAK not in str(logs)


def test_a_worker_and_a_queue_of_its_own(make_settings: Any) -> None:
    worker = build_sandbox_worker(make_settings(), burst=True)
    assert list(worker.functions) == [SANDBOX_JOB_NAME, SANDBOX_RECOVERY_JOB_NAME]
    assert worker.queue_name == SANDBOX_QUEUE != REVIEW_QUEUE
    assert worker.job_serializer is serialize_job
    assert worker.job_deserializer is deserialize_job
    job = worker.functions[SANDBOX_JOB_NAME]
    assert (job.max_tries, job.keep_result_s) == (1, 0)
    assert job.timeout_s == SANDBOX_TIMEOUT_SECONDS
    [sweep] = worker.cron_jobs
    assert (sweep.run_at_startup, sweep.second, sweep.minute) == (True, 20, None)
    assert (sweep.unique, sweep.max_tries) == (True, 1)


def test_every_limit_is_above_those_inside_it() -> None:
    containers = INSTALL_SECONDS + MAX_TARGETS * 2 * TEST_SECONDS
    assert containers < EXECUTION_TIMEOUT.total_seconds() < SANDBOX_TIMEOUT_SECONDS
    assert STUCK_AFTER.total_seconds() > SANDBOX_TIMEOUT_SECONDS


class _Stub:
    def __init__(self) -> None:
        self.events: list[str] = []

    def start(self) -> None:
        self.events.append("start")

    async def aclose(self) -> None:
        self.events.append("closed")


@pytest.mark.parametrize("configured", [False, True])
async def test_it_starts_and_stops_without_docker(
    make_settings: Any, monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    def connect() -> Any:
        raise AssertionError("the start must not need Docker")

    made: list[dict[str, Any]] = []
    real = LlmClient

    def client(*args: Any, **options: Any) -> Any:
        made.append(options)
        return real(*args, **options)

    tracer, provider = _Stub(), _Stub()
    monkeypatch.setattr(sandbox_worker, "connect", connect)
    monkeypatch.setattr(sandbox_worker, "LlmClient", client)
    if configured:
        monkeypatch.setattr(sandbox_worker, "build_tracer", lambda _: tracer)
        monkeypatch.setattr(sandbox_worker, "build_live_provider", lambda _: provider)
        monkeypatch.setattr(
            sandbox_worker, "build_github_app_auth", lambda *_, **__: object()
        )
    ctx: dict[str, Any] = {"settings": make_settings(), "redis": Redis()}

    await startup(ctx)
    runs = ctx[SANDBOX_RUNS]
    await shutdown(ctx)

    assert isinstance(runs, SandboxRuns) if configured else runs is None
    assert made[0]["stage"] is RunStage.SANDBOX
    assert ctx["keep_storing"].cancelled()
    if configured:
        assert (tracer.events, provider.events) == (["start", "closed"], ["closed"])


@pytest.mark.parametrize(
    ("app_env", "runtime"), [("production", "runsc"), ("local", "runc")]
)
async def test_the_start_says_how_the_tests_will_be_run(
    make_settings: Any, app_env: str, runtime: str
) -> None:
    settings = make_settings().model_copy(update={"app_env": Environment(app_env)})
    ctx: dict[str, Any] = {"settings": settings, "redis": Redis()}
    with capture_logs() as logs:
        await startup(ctx)
    await shutdown(ctx)
    assert logs[0] == {
        "event": "sandbox_worker_started",
        "log_level": "info",
        "app_env": app_env,
        "runtime": runtime,
    }


async def test_a_start_that_failed_can_be_stopped() -> None:
    await shutdown({})


def test_ctrl_c_is_no_error(
    make_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Worker:
        def run(self) -> None:
            raise KeyboardInterrupt

    monkeypatch.setattr(sandbox_worker, "get_settings", make_settings)
    monkeypatch.setattr(sandbox_worker, "configure_logging", lambda *_: None)
    monkeypatch.setattr(sandbox_worker, "build_sandbox_worker", lambda _: Worker())
    sandbox_worker.main()


def _modules_with(word: str) -> list[str]:
    return sorted(
        path.relative_to(SOURCE).as_posix()
        for path in SOURCE.rglob("*.py")
        if any(
            ast.unparse(node).endswith(word)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Attribute | ast.alias)
        )
    )


def test_one_process_may_use_docker_and_the_stage_of_the_sandbox() -> None:
    assert _modules_with("RunStage.SANDBOX") == ["jobs/sandbox_worker.py"]
    assert _modules_with("RunStage") == ["jobs/sandbox_worker.py"]
    used = [
        path.relative_to(SOURCE).as_posix()
        for path in SOURCE.rglob("*.py")
        if "app.sandbox.docker_engine" in path.read_text(encoding="utf-8")
        and not path.is_relative_to(SOURCE / "sandbox")
    ]
    assert used == ["jobs/sandbox_worker.py"]


def test_nothing_is_committed_or_written_to_github() -> None:
    source = (SOURCE / "services" / "sandbox_runs.py").read_text(encoding="utf-8")
    for word in (
        "app.github.reviews",
        "app.github.comments",
        "app.github.client",
        '"write"',
    ):
        assert word not in source, word
