"""Traces for Langfuse: what is in them, and that no review ever notices them.

Nobody talks to Langfuse: an ``httpx.MockTransport`` stands in for it.
"""

import ast
import asyncio
import base64
import io
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, fields, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from app.core.logging import configure_logging
from app.core.money import TokenUsage
from app.jobs import review_worker
from app.llm import client as client_module
from app.llm import tracing
from app.llm.tracing import MAX_WAITING, CallTrace, Tracer, build_tracer
from app.llm.types import LlmAnswer, LlmFailure, LlmRefusal
from app.models import LlmOutcome, LlmTask
from support.accounts import SessionFactory
from support.budget import TEST_MODEL
from support.llm import (
    MARKERS,
    USAGE_COST,
    HangingProvider,
    LlmWorld,
    SettingsFactory,
    answering,
    failing,
    llm_world,
)

HOST = "https://langfuse.test"
PUBLIC_KEY = "pk-PUBLIC-MARKER-31"
# DUMMY, TEST-ONLY VALUE - not a secret.
# pragma: allowlist nextline secret
SECRET_KEY = "sk-SECRET-MARKER-72"
ENDED = 1_800_000_000_000_000_000

CALL = CallTrace(
    review_run_id=41,
    task=LlmTask.REVIEW,
    model="gpt-6-luna",
    reasoning_effort="low",
    outcome=LlmOutcome.ANSWERED,
    usage=TokenUsage(100, 30, 20, 7),
    cost_usd=Decimal("0.0000012300"),
    duration_ms=1_500,
    simulated=False,
)

Answer = Callable[[httpx.Request], Awaitable[httpx.Response]]


@dataclass
class Langfuse:
    """Stands in for the other side."""

    script: Answer | None = None
    requests: list[httpx.Request] = field(default_factory=list)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.script is not None:
            return await self.script(request)
        return httpx.Response(200, json={})

    def tracer(self, **changes: Any) -> Tracer:
        values: dict[str, Any] = {
            "host": HOST,
            "public_key": PUBLIC_KEY,
            "secret_key": SECRET_KEY,
            "environment": "test",
            "transport": httpx.MockTransport(self),
            "send_every": 0.01,
            "now_ns": lambda: ENDED,
        }
        return Tracer(**{**values, **changes})

    def spans(self) -> list[dict[str, Any]]:
        return [
            span
            for request in self.requests
            for resource in json.loads(request.content)["resourceSpans"]
            for scope in resource["scopeSpans"]
            for span in scope["spans"]
        ]

    def attributes(self) -> list[dict[str, Any]]:
        return [_plain(span["attributes"]) for span in self.spans()]


def _plain(attributes: list[dict[str, Any]]) -> dict[str, Any]:
    return {one["key"]: next(iter(one["value"].values())) for one in attributes}


async def _sent(call: CallTrace) -> Langfuse:
    langfuse = Langfuse()
    tracer = langfuse.tracer()
    tracer.start()
    tracer.record(call)
    await tracer.aclose()
    return langfuse


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.fixture
def logs() -> io.StringIO:
    stream = io.StringIO()
    configure_logging("DEBUG", "json", stream)
    return stream


# --- What is sent --------------------------------------------------------------------


async def test_one_call_is_sent_with_exactly_this() -> None:
    langfuse = await _sent(CALL)

    [request] = langfuse.requests
    assert (request.method, str(request.url)) == (
        "POST",
        f"{HOST}/api/public/otel/v1/traces",
    )
    keys = base64.b64encode(f"{PUBLIC_KEY}:{SECRET_KEY}".encode()).decode()
    assert request.headers["authorization"] == f"Basic {keys}"
    assert request.headers["x-langfuse-ingestion-version"] == "4"
    assert request.headers["content-type"] == "application/json"

    [resource] = json.loads(request.content)["resourceSpans"]
    assert _plain(resource["resource"]["attributes"]) == {
        "service.name": "codesage",
        "langfuse.environment": "test",
    }
    [span] = langfuse.spans()
    assert re.fullmatch("[0-9a-f]{32}", span["traceId"])
    assert re.fullmatch("[0-9a-f]{16}", span["spanId"])
    assert span["name"] == "llm_review"
    assert int(span["endTimeUnixNano"]) == ENDED
    assert int(span["startTimeUnixNano"]) == ENDED - 1_500_000_000
    assert set(span) == {
        "traceId",
        "spanId",
        "name",
        "kind",
        "startTimeUnixNano",
        "endTimeUnixNano",
        "attributes",
        "status",
    }
    [attributes] = langfuse.attributes()
    usage = json.loads(attributes.pop("langfuse.observation.usage_details"))
    # The parts do not overlap: the other side adds them up.
    assert usage == {
        "input": 50,
        "input_cached_tokens": 30,
        "input_cache_creation": 20,
        "output": 7,
        "total": 107,
    }
    assert attributes == {
        "langfuse.trace.name": "review_run",
        "langfuse.observation.type": "generation",
        "langfuse.observation.level": "DEFAULT",
        "langfuse.observation.model.name": "gpt-6-luna",
        "langfuse.observation.cost_details": '{"total": 0.0000012300}',
        "langfuse.observation.metadata.review_run_id": "41",
        "langfuse.observation.metadata.task": "review",
        "langfuse.observation.metadata.model": "gpt-6-luna",
        "langfuse.observation.metadata.reasoning_effort": "low",
        "langfuse.observation.metadata.outcome": "answered",
        "langfuse.observation.metadata.simulated": False,
        "langfuse.observation.metadata.cost_known": True,
    }


def test_there_is_no_field_for_a_text_a_path_or_a_name() -> None:
    """Whoever adds one here has to answer for it."""
    assert {one.name: str(one.type) for one in fields(CallTrace)} == {
        "review_run_id": "<class 'int'>",
        "task": "<enum 'LlmTask'>",
        "model": "<class 'str'>",
        "reasoning_effort": "typing.Literal['none', 'low', 'medium', 'high']",
        "outcome": "<enum 'LlmOutcome'>",
        "usage": "app.core.money.TokenUsage | None",
        "cost_usd": "decimal.Decimal | None",
        "duration_ms": "<class 'int'>",
        "simulated": "<class 'bool'>",
    }


async def test_an_unknown_cost_is_not_left_to_be_guessed() -> None:
    """Langfuse has prices of its own for a model whose name it gets."""
    langfuse = await _sent(
        replace(CALL, cost_usd=None, usage=None, outcome=LlmOutcome.TIMEOUT)
    )
    [attributes] = langfuse.attributes()
    for name in ("model.name", "cost_details", "usage_details"):
        assert f"langfuse.observation.{name}" not in attributes
    assert attributes["langfuse.observation.metadata.cost_known"] is False
    assert attributes["langfuse.observation.level"] == "WARNING"


async def test_the_calls_of_a_run_are_one_trace() -> None:
    langfuse = Langfuse()
    tracer = langfuse.tracer()
    tracer.start()
    for run_id in (1, 1, 2):
        tracer.record(replace(CALL, review_run_id=run_id))
    await tracer.aclose()

    first, second, other = langfuse.spans()
    assert first["traceId"] == second["traceId"] != other["traceId"]
    assert len({span["spanId"] for span in (first, second, other)}) == 3
    # Together, in one request.
    assert len(langfuse.requests) == 1


# --- No review notices it -------------------------------------------------------------


async def test_it_is_sent_without_being_asked_again() -> None:
    langfuse = Langfuse()
    tracer = langfuse.tracer()
    tracer.start()
    for count in (1, 2):
        tracer.record(CALL)
        await _until(lambda count=count: len(langfuse.requests) == count)  # type: ignore[misc]
    await tracer.aclose()
    assert len(langfuse.spans()) == 2


async def test_many_go_in_several_requests_and_none_is_lost() -> None:
    langfuse = Langfuse()
    tracer = langfuse.tracer()
    tracer.start()
    for _ in range(120):
        tracer.record(CALL)
    await tracer.aclose()
    assert len(langfuse.requests) == 3
    assert len({span["spanId"] for span in langfuse.spans()}) == 120


async def test_a_full_list_drops_and_says_so(logs: io.StringIO) -> None:
    langfuse = Langfuse()
    tracer = langfuse.tracer()
    for _ in range(MAX_WAITING + 3):
        tracer.record(CALL)
    tracer.start()
    await tracer.aclose()

    assert len(langfuse.spans()) == MAX_WAITING
    [line] = [x for x in logs.getvalue().splitlines() if "llm_traces_dropped" in x]
    assert json.loads(line)["count"] == 3


@pytest.mark.parametrize("status", [302, 400, 401, 429, 500, 503])
async def test_a_refusal_is_logged_and_not_tried_again(
    logs: io.StringIO, status: int
) -> None:
    async def refuse(request: httpx.Request) -> httpx.Response:
        headers = {"location": "https://elsewhere.test/"}
        return httpx.Response(status, headers=headers, text="ERROR-MARKER-e9a2")

    langfuse = Langfuse(refuse)
    tracer = langfuse.tracer()
    tracer.start()
    tracer.record(CALL)
    await tracer.aclose()

    assert [str(r.url.host) for r in langfuse.requests] == ["langfuse.test"]
    assert "llm_traces_not_sent" in logs.getvalue()
    assert f'"http_status": {status}' in logs.getvalue()
    for secret in (SECRET_KEY, PUBLIC_KEY, "ERROR-MARKER-e9a2"):
        assert secret not in logs.getvalue()


async def test_after_an_error_the_next_ones_are_sent(logs: io.StringIO) -> None:
    async def fail_once(request: httpx.Request) -> httpx.Response:
        if len(langfuse.requests) == 1:
            raise httpx.ConnectError(f"ERROR-MARKER-e9a2 {SECRET_KEY}")
        return httpx.Response(200)

    langfuse = Langfuse(fail_once)
    tracer = langfuse.tracer()
    tracer.start()
    tracer.record(CALL)
    await _until(lambda: "llm_traces_not_sent" in logs.getvalue())
    tracer.record(CALL)
    await tracer.aclose()

    assert len(langfuse.requests) == 2
    assert "ConnectError" in logs.getvalue()
    assert "MARKER" not in logs.getvalue()


async def _never(request: httpx.Request) -> httpx.Response:
    await asyncio.Event().wait()
    raise AssertionError("nobody sets that event")


async def test_a_request_has_a_time_limit(logs: io.StringIO) -> None:
    langfuse = Langfuse(_never)
    tracer = langfuse.tracer(send_timeout=0.05)
    tracer.start()
    tracer.record(CALL)
    await _until(lambda: "TimeoutError" in logs.getvalue())
    await tracer.aclose()


async def test_the_end_does_not_wait_for_a_side_that_hangs() -> None:
    langfuse = Langfuse(_never)
    tracer = langfuse.tracer(last_send=0.05)
    tracer.start()
    tracer.record(CALL)
    started = time.monotonic()
    await tracer.aclose()
    assert time.monotonic() - started < 2
    # Nothing is taken any more, and nothing raises.
    tracer.record(CALL)
    assert len(langfuse.requests) == 1


async def test_the_end_without_a_call_is_quick() -> None:
    langfuse = Langfuse()
    started = langfuse.tracer()
    started.start()
    await asyncio.wait_for(started.aclose(), 1)
    await asyncio.wait_for(langfuse.tracer().aclose(), 1)
    assert langfuse.requests == []


async def test_recording_never_raises(logs: io.StringIO) -> None:
    langfuse = Langfuse()
    tracer = langfuse.tracer()
    tracer.start()
    wrong: Any = "ERROR-MARKER-e9a2"
    tracer.record(replace(CALL, outcome=wrong))
    tracer.record(wrong)
    await tracer.aclose()
    assert langfuse.requests == []
    assert logs.getvalue().count("llm_trace_not_made") == 2
    assert "MARKER" not in logs.getvalue()


# --- Nothing by itself ----------------------------------------------------------------


def test_no_library_reports_on_its_own() -> None:
    """The SDK of Langfuse would register a tracer for the whole process, and FastAPI
    and others begin to report to one as soon as it exists."""
    source_dir = Path(tracing.__file__).parents[1]
    for path in source_dir.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                assert name.split(".")[0] not in ("langfuse", "opentelemetry"), path
    lock = (source_dir.parents[1] / "uv.lock").read_text(encoding="utf-8")
    assert 'name = "langfuse"' not in lock
    assert 'name = "opentelemetry-sdk"' not in lock


async def test_the_environment_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTPS_PROXY", "ALL_PROXY", "LANGFUSE_BASE_URL"):
        monkeypatch.setenv(name, "http://elsewhere.test:1")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "user.name=NAME-MARKER")
    langfuse = await _sent(CALL)
    [request] = langfuse.requests
    assert request.url.host == "langfuse.test"
    assert b"MARKER" not in request.content


# --- Settings -------------------------------------------------------------------------

ALL = {
    "langfuse_host": HOST,
    "langfuse_public_key": PUBLIC_KEY,
    "langfuse_secret_key": SECRET_KEY,
}


def test_it_is_off_unless_it_is_set_up(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert build_tracer(make_settings()) is None
    for name in ALL:
        monkeypatch.setenv(name.upper(), "  ")
    assert build_tracer(make_settings()) is None


async def test_with_all_three_it_is_on(make_settings: SettingsFactory) -> None:
    tracer = build_tracer(make_settings(**ALL))
    assert tracer is not None
    await tracer.aclose()


@pytest.mark.parametrize("missing", ALL)
def test_a_part_of_the_settings_stops_the_start(
    make_settings: SettingsFactory, missing: str
) -> None:
    with pytest.raises(ValidationError, match="must be set together") as caught:
        make_settings(**{**ALL, missing: None})
    assert SECRET_KEY not in str(caught.value)


@pytest.mark.parametrize(
    "host",
    [
        "http://langfuse.test",
        "langfuse.test",
        # DUMMY, TEST-ONLY VALUE - not a secret.
        # pragma: allowlist nextline secret
        "https://user:pass@langfuse.test",
        "https://langfuse.test/path",
        "https://langfuse.test?x=1",
        "ftp://langfuse.test",
    ],
)
def test_the_host_has_to_be_https_and_nothing_else(
    make_settings: SettingsFactory, host: str
) -> None:
    with pytest.raises(ValidationError, match="langfuse_host"):
        make_settings(**{**ALL, "langfuse_host": host})


@pytest.mark.parametrize("host", ["http://127.0.0.1:3000", "https://langfuse.test/"])
def test_this_machine_may_do_without_https(
    make_settings: SettingsFactory, host: str
) -> None:
    settings = make_settings(**{**ALL, "langfuse_host": host})
    assert settings.langfuse_host == host.rstrip("/")


def test_the_secret_key_is_never_shown(make_settings: SettingsFactory) -> None:
    assert SECRET_KEY not in repr(make_settings(**ALL))


# --- Together with the client ---------------------------------------------------------


@pytest.fixture
async def world(
    committing_sessions: SessionFactory, make_settings: SettingsFactory
) -> LlmWorld:
    return await llm_world(committing_sessions, make_settings)


@pytest.mark.db
async def test_a_real_call_is_traced_with_what_it_was_charged(world: LlmWorld) -> None:
    langfuse = Langfuse()
    tracer = langfuse.tracer()
    tracer.start()

    result = await world.client(answering(), tracer=tracer).ask(world.request())
    await tracer.aclose()

    assert isinstance(result, LlmAnswer)
    [attributes] = langfuse.attributes()
    about = "langfuse.observation."
    cost = json.loads(attributes[about + "cost_details"], parse_float=Decimal)
    assert cost == {"total": USAGE_COST}
    assert json.loads(attributes[about + "usage_details"])["total"] == 200
    assert attributes[about + "metadata.review_run_id"] == str(world.run_id)
    assert attributes[about + "metadata.model"] == TEST_MODEL
    assert attributes[about + "metadata.simulated"] is False
    # Nothing that was sent or answered, and nobody's name.
    sent = langfuse.requests[0].content.decode()
    names = await world.rows("SELECT full_name FROM repositories")
    accounts = await world.rows("SELECT account_login FROM installations")
    for text in (*MARKERS, *(row[0] for row in (*names, *accounts))):
        assert text not in sent


@pytest.mark.db
async def test_a_call_of_unknown_cost_is_traced_with_the_whole_charge(
    world: LlmWorld,
) -> None:
    langfuse = Langfuse()
    tracer = langfuse.tracer()
    tracer.start()
    client = world.client(failing(TimeoutError()), tracer=tracer)
    assert await client.ask(world.request()) == LlmFailure(LlmOutcome.TIMEOUT)
    await tracer.aclose()

    [row] = await world.reservations()
    [attributes] = langfuse.attributes()
    cost = attributes["langfuse.observation.cost_details"]
    assert json.loads(cost, parse_float=Decimal) == {"total": row.reserved_usd}
    assert attributes["langfuse.observation.metadata.outcome"] == "timeout"
    assert "langfuse.observation.usage_details" not in attributes


@pytest.mark.db
async def test_a_simulated_call_says_so_and_a_refused_one_is_no_call(
    world: LlmWorld,
) -> None:
    langfuse = Langfuse()
    tracer = langfuse.tracer()
    tracer.start()
    off = world.client(None, settings={"openai_live": False}, tracer=tracer)
    assert isinstance(await off.ask(world.request()), LlmAnswer)
    refused = await world.client(None, tracer=tracer).ask(world.request())
    assert isinstance(refused, LlmRefusal)
    await tracer.aclose()

    [attributes] = langfuse.attributes()
    assert attributes["langfuse.observation.metadata.simulated"] is True
    assert attributes["langfuse.observation.cost_details"] == '{"total": 0}'


@pytest.mark.db
async def test_a_side_that_hangs_does_not_hold_up_a_call(world: LlmWorld) -> None:
    langfuse = Langfuse(_never)
    tracer = langfuse.tracer(last_send=0.01)
    tracer.start()
    client = world.client(answering(), tracer=tracer)
    for _ in range(2):
        async with asyncio.timeout(10):
            assert isinstance(await client.ask(world.request()), LlmAnswer)
    await tracer.aclose()
    assert await world.statuses() == ["settled", "settled"]


@pytest.mark.db
@pytest.mark.parametrize("hangs", [False, True])
async def test_a_cost_that_cannot_be_read_changes_nothing(
    world: LlmWorld, monkeypatch: pytest.MonkeyPatch, hangs: bool
) -> None:
    async def broken(*_: object) -> Decimal:
        if hangs:
            await asyncio.Event().wait()
        raise OSError("the database is gone")

    monkeypatch.setattr(client_module, "charged_usd", broken)
    monkeypatch.setattr(client_module, "TRACE_COST_SECONDS", 0.05 if hangs else 2)
    langfuse = Langfuse()
    tracer = langfuse.tracer()
    tracer.start()
    result = await world.client(answering(), tracer=tracer).ask(world.request())
    await tracer.aclose()

    assert isinstance(result, LlmAnswer)
    [attributes] = langfuse.attributes()
    assert attributes["langfuse.observation.metadata.cost_known"] is False
    assert len(await world.ledger()) == 1


@pytest.mark.db
async def test_a_cancelled_call_is_traced_and_stays_cancelled(world: LlmWorld) -> None:
    langfuse = Langfuse()
    tracer = langfuse.tracer()
    tracer.start()
    provider = HangingProvider()
    asking = asyncio.create_task(
        world.client(provider, tracer=tracer).ask(world.request())
    )
    await provider.asked.wait()
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    await tracer.aclose()
    [attributes] = langfuse.attributes()
    assert attributes["langfuse.observation.metadata.outcome"] == "connection_lost"


async def test_the_worker_starts_it_and_ends_it(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    langfuse = Langfuse()
    made: list[Tracer] = []

    def build(settings: Any) -> Tracer:
        made.append(langfuse.tracer())
        return made[0]

    monkeypatch.setattr(review_worker, "build_tracer", build)
    ctx: dict[str, Any] = {"settings": make_settings(), "redis": None}
    await review_worker.startup(ctx)
    made[0].record(CALL)
    await review_worker.shutdown(ctx)
    assert len(langfuse.spans()) == 1
