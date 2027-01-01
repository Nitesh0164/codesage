"""The LLM client: when a call is made, and what is on record afterwards.

The gate, the settler and the database are the real ones, with real commits.
Only the provider is a stand-in. "On record" always means the reservation, the
three budgets and the ledger together.
"""

import asyncio
import io
import socket
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpcore
import httpcore2
import httpx
import httpx2
import pytest
import respx
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import configure_logging
from app.llm import client as client_module
from app.llm.client import CALL_TIMEOUT, LlmClient
from app.llm.openai_provider import OpenAIProvider
from app.llm.providers import FakeProvider, Provider, ProviderHttpError
from app.llm.tokens import max_input_tokens
from app.llm.types import (
    EarlierAnswer,
    LlmAnswer,
    LlmFailure,
    LlmRefusal,
    LlmResult,
    OutputSchema,
    ProviderAnswer,
    ProviderRequest,
    ReportedUsage,
    ToolResult,
    Turn,
)
from app.models import LlmOutcome, LlmTask
from app.models.usage_ledger import LlmProvider
from app.repositories import usage_ledger
from app.repositories.budgets import BudgetLimits
from app.repositories.context import SystemContext
from app.services.budget import DISPATCHED_GRACE, Dispatch, Refusal, Reserved
from app.services.budget_reserve import BudgetGate
from app.services.budget_settle import BudgetSettler
from support.accounts import SessionFactory
from support.budget import TEST_MODEL
from support.database import APP_TABLES
from support.llm import (
    ANSWER,
    API_KEY,
    CALL,
    CONTENT,
    ERROR,
    INSTRUCTIONS,
    MARKERS,
    NOTHING,
    PLENTY,
    SCHEMA,
    TOOL,
    USAGE,
    USAGE_COST,
    HangingProvider,
    LlmWorld,
    ScriptedProvider,
    SettingsFactory,
    answer,
    answering,
    failing,
    llm_world,
)

pytestmark = pytest.mark.db

REAL = LlmAnswer(text=ANSWER, truncated=False, simulated=False)
FAKE = LlmAnswer(text=FakeProvider.TEXT, truncated=False, simulated=True)
MEASURED = max_input_tokens(INSTRUCTIONS, CONTENT)
MAX_OUTPUT = 2_000
# At the highest input price of 3 and the output price of 8 dollars.
IN_FULL = Decimal(MEASURED * 3 + MAX_OUTPUT * 8) / 1_000_000
_STOP = "UPDATE app_settings SET ai_emergency_stop = true"
_AI_OFF = "UPDATE app_settings SET ai_enabled = false"


@pytest.fixture
async def world(
    committing_sessions: SessionFactory, make_settings: SettingsFactory
) -> LlmWorld:
    return await llm_world(committing_sessions, make_settings)


async def _nothing_happened(world: LlmWorld) -> None:
    assert await world.reservations() == []
    assert await world.ledger() == []
    assert await world.money() == (NOTHING, NOTHING)


async def _was_released(world: LlmWorld, provider: ScriptedProvider) -> None:
    """Reserved, never sent, and given back."""
    assert provider.requests == []
    assert await world.statuses() == ["released"]
    assert await world.money() == (NOTHING, NOTHING)
    assert await world.ledger() == []


# --- At the same time ---------------------------------------------------------------


async def _until_waiting(world: LlmWorld, count: int = 1) -> None:
    """Returns when ``count`` connections wait for a lock."""
    for _ in range(400):
        found = await world.rows(
            "SELECT pid FROM pg_stat_activity WHERE datname = current_database() "
            "AND cardinality(pg_blocking_pids(pid)) > 0"
        )
        if len(found) >= count:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("nobody waited")


@asynccontextmanager
async def _holding(world: LlmWorld, statement: str) -> AsyncIterator[AsyncSession]:
    """A transaction that has done this and is still open. Commits at the end."""
    async with world.factory() as session, session.begin():
        await session.execute(text(statement))
        yield session


async def _cancel(task: "asyncio.Task[LlmResult]") -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)


Hook = Callable[[], Awaitable[None]]


class HookedGate(BudgetGate):
    """The real gate. The test can do something right after a reservation, and
    right before or after a dispatch."""

    after_reserve: Hook | None = None
    before_dispatch: Hook | None = None
    after_dispatch: Hook | None = None

    async def reserve(self, **call: Any) -> Reserved | Refusal:
        result = await super().reserve(**call)
        if self.after_reserve is not None:
            await self.after_reserve()
        return result

    async def dispatch(self, reservation_id: int) -> Dispatch:
        if self.before_dispatch is not None:
            await self.before_dispatch()
        result = await super().dispatch(reservation_id)
        if self.after_dispatch is not None:
            await self.after_dispatch()
        return result


def _hooked(world: LlmWorld) -> HookedGate:
    limits = BudgetLimits(global_day=PLENTY, global_month=PLENTY, account_month=PLENTY)
    return HookedGate(world.factory, limits=limits, unsaved=world.unsaved)


# --- One call -----------------------------------------------------------------------


async def test_a_real_call_is_reserved_sent_once_and_settled(world: LlmWorld) -> None:
    provider = ScriptedProvider()
    times = iter([10.0, 11.5])
    client = world.client(provider, timer=lambda: next(times))

    assert await client.ask(world.request()) == REAL

    assert provider.requests == [
        ProviderRequest(
            model=TEST_MODEL,
            reasoning_effort="low",
            max_output_tokens=MAX_OUTPUT,
            instructions=INSTRUCTIONS,
            content=CONTENT,
        )
    ]
    [row] = await world.reservations()
    assert (row.status, row.charged_usd) == ("settled", USAGE_COST)
    assert (row.input_tokens, row.max_output_tokens) == (MEASURED, MAX_OUTPUT)
    assert (row.review_run_id, row.reserved_usd) == (world.run_id, IN_FULL)
    assert (row.used_input_tokens, row.used_output_tokens) == (100, 100)
    assert await world.money() == (NOTHING, USAGE_COST)
    [entry] = await world.ledger()
    assert (entry.reservation_id, entry.provider) == (row.id, "openai")
    assert (entry.repository_id, entry.review_run_id) == (
        world.repository_id,
        world.run_id,
    )
    assert (entry.model, entry.task, entry.reasoning_effort) == (
        TEST_MODEL,
        "review",
        "low",
    )
    assert (entry.outcome, entry.http_status) == ("answered", None)
    assert entry.duration_ms == 1_500


@pytest.mark.parametrize(
    ("task", "effort"), [(LlmTask.REVIEW, "high"), (LlmTask.TESTS, "none")]
)
async def test_each_task_has_its_reasoning_effort(
    world: LlmWorld, task: LlmTask, effort: str
) -> None:
    provider = ScriptedProvider()
    settings = {
        "llm_reasoning_effort_review": "high",
        "llm_reasoning_effort_tests": "none",
    }

    await world.client(provider, settings=settings).ask(world.request(task=task))

    assert [request.reasoning_effort for request in provider.requests] == [effort]
    [entry] = await world.ledger()
    assert (entry.task, entry.reasoning_effort) == (task.value, effort)


# --- Real or simulated --------------------------------------------------------------


@pytest.mark.parametrize("openai_live", [True, False])
@pytest.mark.parametrize("ai_enabled", [True, False])
async def test_a_real_call_needs_both_switches(
    world: LlmWorld, openai_live: bool, ai_enabled: bool
) -> None:
    if not ai_enabled:
        await world.execute(_AI_OFF)
    provider = ScriptedProvider()
    client = world.client(provider, settings={"openai_live": openai_live})

    result = await client.ask(world.request())

    if openai_live and ai_enabled:
        assert result == REAL
        assert len(provider.requests) == 1
        return
    assert result == FAKE
    assert provider.requests == []
    assert await world.reservations() == []
    assert await world.money() == (NOTHING, NOTHING)
    [entry] = await world.ledger()
    assert (entry.provider, entry.reservation_id) == ("fake", None)
    assert (entry.outcome, entry.review_run_id) == ("answered", world.run_id)


async def test_the_switch_is_read_for_every_call(world: LlmWorld) -> None:
    provider = ScriptedProvider()
    client = world.client(provider)

    assert await client.ask(world.request()) == REAL
    await world.execute(_AI_OFF)
    assert await client.ask(world.request()) == FAKE
    await world.execute("UPDATE app_settings SET ai_enabled = true")
    assert await client.ask(world.request()) == REAL

    assert len(provider.requests) == 2


async def test_without_a_live_provider_it_is_a_refusal_not_a_simulation(
    world: LlmWorld,
) -> None:
    client = world.client(None)

    assert await client.ask(world.request()) is LlmRefusal.NO_PROVIDER
    await _nothing_happened(world)

    await world.execute(_AI_OFF)
    assert await client.ask(world.request()) == FAKE


async def test_the_emergency_stop_is_a_refusal_not_a_simulation(
    world: LlmWorld,
) -> None:
    provider = ScriptedProvider()
    await world.execute(_STOP)

    assert await world.client(provider).ask(world.request()) is LlmRefusal.BUDGET
    assert provider.requests == []
    await _nothing_happened(world)


async def test_the_fake_cannot_be_the_live_provider(world: LlmWorld) -> None:
    with pytest.raises(ValueError, match="no live provider"):
        world.client(FakeProvider())


@pytest.mark.parametrize("limit", [timedelta(0), DISPATCHED_GRACE])
async def test_a_call_ends_before_the_clean_up_comes(
    world: LlmWorld, limit: timedelta
) -> None:
    assert timedelta(0) < CALL_TIMEOUT < DISPATCHED_GRACE
    with pytest.raises(ValueError, match="before the clean-up"):
        world.client(None, call_timeout=limit)


# --- Refused before anything is reserved --------------------------------------------


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("why", ["consent", "run_over", "other_repository"])
async def test_a_run_that_may_not_go_on(world: LlmWorld, live: bool, why: str) -> None:
    provider = ScriptedProvider()
    client = world.client(provider, settings={"openai_live": live})
    request = world.request()
    if why == "consent":
        await world.withdraw_consent()
    elif why == "run_over":
        await world.execute("UPDATE review_runs SET status = 'superseded'")
    else:
        request = world.request(repository_id=world.t.repo_b)

    assert await client.ask(request) is LlmRefusal.NOT_AUTHORIZED

    assert provider.requests == []
    await _nothing_happened(world)


async def test_consent_for_an_older_text_is_none(world: LlmWorld) -> None:
    client = LlmClient(
        world.factory,
        world.settings(),
        gate=world.gate(),
        settler=world.settler(),
        text_version="v2",
        live_provider=ScriptedProvider(),
    )

    assert await client.ask(world.request()) is LlmRefusal.NOT_AUTHORIZED


@pytest.mark.parametrize("live", [True, False])
async def test_the_input_is_measured_before_the_call(
    world: LlmWorld, live: bool
) -> None:
    provider = ScriptedProvider()
    client = world.client(
        provider,
        settings={"openai_live": live, "llm_max_input_tokens_per_call": MEASURED},
    )

    longer = world.request(content=CONTENT + "x")
    assert await client.ask(longer) is LlmRefusal.INPUT_TOO_LARGE
    assert provider.requests == []
    await _nothing_happened(world)

    assert isinstance(await client.ask(world.request()), LlmAnswer)


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("part", ["instructions", "content"])
async def test_half_a_character_is_refused_before_anything_is_reserved(
    world: LlmWorld, live: bool, part: str
) -> None:
    provider = ScriptedProvider()
    client = world.client(provider, settings={"openai_live": live})

    broken = world.request(**{part: "title \ud800"})

    assert await client.ask(broken) is LlmRefusal.INPUT_NOT_TEXT
    assert provider.requests == []
    await _nothing_happened(world)


# --- The tokens of a run ------------------------------------------------------------


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize(
    ("limit", "enough"),
    [
        # The first call used less than it might have. What it DID use counts.
        ("llm_max_input_tokens_per_run", MEASURED),
        ("llm_max_output_tokens_per_run", MAX_OUTPUT),
    ],
)
async def test_what_earlier_calls_used_counts(
    world: LlmWorld, live: bool, limit: str, enough: int
) -> None:
    used = 100
    if not live:
        fake = await FakeProvider().answer(
            ProviderRequest(TEST_MODEL, "low", MAX_OUTPUT, INSTRUCTIONS, CONTENT)
        )
        assert fake.usage is not None
        counted = {
            "llm_max_input_tokens_per_run": fake.usage.input_tokens,
            "llm_max_output_tokens_per_run": fake.usage.output_tokens,
        }[limit]
        assert isinstance(counted, int)
        used = counted
    settings = {
        "openai_live": live,
        "llm_max_input_tokens_per_call": MEASURED,
        limit: enough + used,
    }
    client = world.client(ScriptedProvider(), settings=settings)

    assert isinstance(await client.ask(world.request()), LlmAnswer)
    assert isinstance(await client.ask(world.request()), LlmAnswer)
    assert await client.ask(world.request()) is LlmRefusal.RUN_LIMIT
    assert len(await world.ledger()) == 2

    # Another run has its own.
    other = world.request(review_run_id=await world.add_run("another-delivery"))
    assert isinstance(await client.ask(other), LlmAnswer)


@pytest.mark.parametrize(
    ("error", "fits"),
    [
        # Nobody knows what it used: everything that was reserved counts.
        (ConnectionResetError(), False),
        (None, True),
    ],
)
async def test_an_unknown_call_counts_in_full_and_a_released_one_not_at_all(
    world: LlmWorld, error: Exception | None, fits: bool
) -> None:
    settings = {"llm_max_output_tokens_per_run": 2 * MAX_OUTPUT - 1}
    if error is not None:
        await world.client(failing(error), settings=settings).ask(world.request())
        assert await world.statuses() == ["settled_unknown"]
    else:
        gate = _hooked(world)

        async def off() -> None:
            await world.execute(_AI_OFF)

        gate.after_reserve = off
        await world.client(ScriptedProvider(), gate=gate).ask(world.request())
        assert await world.statuses() == ["released"]
        await world.execute("UPDATE app_settings SET ai_enabled = true")

    result = await world.client(ScriptedProvider(), settings=settings).ask(
        world.request()
    )

    assert result == (REAL if fits else LlmRefusal.RUN_LIMIT)


async def test_a_call_under_way_counts_in_full(world: LlmWorld) -> None:
    settings = {"llm_max_output_tokens_per_run": 2 * MAX_OUTPUT - 1}
    hanging, second = HangingProvider(), ScriptedProvider()
    task = asyncio.create_task(
        world.client(hanging, settings=settings).ask(world.request())
    )
    await asyncio.wait_for(hanging.asked.wait(), 10)

    answer = await world.client(second, settings=settings).ask(world.request())
    await _cancel(task)

    assert answer is LlmRefusal.RUN_LIMIT
    assert second.requests == []


@pytest.mark.parametrize("processes", [1, 2])
async def test_two_at_once_do_not_share_the_last_room_of_a_run(
    world: LlmWorld, processes: int
) -> None:
    provider = ScriptedProvider()
    settings = {"llm_max_output_tokens_per_run": MAX_OUTPUT}
    clients = [world.client(provider, settings=settings) for _ in range(processes)] * 2
    # Creates the budget rows, for another run.
    other = world.request(review_run_id=await world.add_run("another-delivery"))
    assert await clients[0].ask(other) == REAL

    month = "SELECT id FROM budget_periods WHERE period = 'month' FOR UPDATE"
    async with _holding(world, month):
        tasks = [asyncio.create_task(one.ask(world.request())) for one in clients[:2]]
        # One waits for the budget. The other process waits for the run; in the
        # same process it waits without the database.
        await _until_waiting(world, processes)
    results = await asyncio.wait_for(asyncio.gather(*tasks), 20)

    assert sorted(results, key=str) == sorted([REAL, LlmRefusal.RUN_LIMIT], key=str)
    assert len(provider.requests) == 2
    assert await world.statuses() == ["settled", "settled"]


async def test_many_at_once_do_not_wait_for_each_others_connection(
    world: LlmWorld,
) -> None:
    provider = ScriptedProvider()
    client = world.client(provider, settings={"llm_max_output_tokens_per_run": 50_000})

    # More than the pool has connections.
    results = await asyncio.wait_for(
        asyncio.gather(*(client.ask(world.request()) for _ in range(15))), 25
    )

    assert results == [REAL] * 15
    # One request for each reservation, and never a second one.
    assert len(provider.requests) == 15
    assert await world.statuses() == ["settled"] * 15
    assert await world.money() == (NOTHING, 15 * USAGE_COST)
    entries = await world.ledger()
    assert len({entry.reservation_id for entry in entries}) == 15


# --- Refused by the budget ----------------------------------------------------------


async def test_a_call_that_does_not_fit_into_the_budget(world: LlmWorld) -> None:
    provider = ScriptedProvider()
    too_little = world.gate(IN_FULL - Decimal("0.00000001"))

    client = world.client(provider, gate=too_little)
    assert await client.ask(world.request()) is LlmRefusal.BUDGET
    assert provider.requests == []
    await _nothing_happened(world)

    enough = world.client(provider, gate=world.gate(IN_FULL))
    assert await enough.ask(world.request()) == REAL


async def test_a_model_without_a_price_is_not_asked(world: LlmWorld) -> None:
    provider = ScriptedProvider()
    client = world.client(provider, settings={"llm_model": "test-model-2"})

    assert await client.ask(world.request()) is LlmRefusal.BUDGET
    assert provider.requests == []


@pytest.mark.parametrize("reason", list(Refusal))
async def test_every_refusal_of_the_gate_is_one_of_the_client(
    world: LlmWorld, reason: Refusal
) -> None:
    class Refusing(BudgetGate):
        async def reserve(self, **call: Any) -> Reserved | Refusal:
            return reason

    gate = Refusing(
        world.factory,
        limits=BudgetLimits(PLENTY, PLENTY, PLENTY),
        unsaved=world.unsaved,
    )
    provider = ScriptedProvider()

    result = await world.client(provider, gate=gate).ask(world.request())

    expected = {
        Refusal.TRY_AGAIN: LlmRefusal.TRY_AGAIN,
        Refusal.UNSAVED_ANSWER: LlmRefusal.TRY_AGAIN,
        Refusal.NO_ACCOUNT: LlmRefusal.NOT_AUTHORIZED,
        Refusal.WRONG_RUN: LlmRefusal.NOT_AUTHORIZED,
    }
    assert result is expected.get(reason, LlmRefusal.BUDGET)
    assert provider.requests == []


# --- Between the reservation and the call -------------------------------------------


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        ("consent", LlmRefusal.NOT_AUTHORIZED),
        ("run_over", LlmRefusal.NOT_AUTHORIZED),
        ("ai_off", LlmRefusal.NOT_AUTHORIZED),
        ("stop", LlmRefusal.BUDGET),
        ("unsaved", LlmRefusal.TRY_AGAIN),
    ],
)
async def test_what_changes_after_the_reservation_still_stops_the_call(
    world: LlmWorld, change: str, refusal: LlmRefusal
) -> None:
    async def happen() -> None:
        if change == "consent":
            await world.withdraw_consent()
        elif change == "run_over":
            await world.execute("UPDATE review_runs SET status = 'superseded'")
        elif change == "ai_off":
            await world.execute(_AI_OFF)
        elif change == "stop":
            await world.execute(_STOP)
        else:
            world.unsaved.keep(987_654, None)

    gate, provider = _hooked(world), ScriptedProvider()
    gate.after_reserve = happen

    assert await world.client(provider, gate=gate).ask(world.request()) is refusal

    await _was_released(world, provider)


@pytest.mark.parametrize("error", [RuntimeError("x"), asyncio.CancelledError()])
async def test_an_error_before_the_dispatch_releases(
    world: LlmWorld, error: BaseException
) -> None:
    async def fail() -> None:
        raise error

    gate, provider = _hooked(world), ScriptedProvider()
    gate.before_dispatch = fail

    with pytest.raises(type(error)):
        await world.client(provider, gate=gate).ask(world.request())

    await _was_released(world, provider)


async def test_a_dispatch_nobody_heard_of_is_not_sent(world: LlmWorld) -> None:
    """It was committed, but the answer got lost. The reservation stands as sent
    and is charged in full by the clean-up: too much, never too little."""

    async def lose_the_answer() -> None:
        raise ConnectionError("the answer got lost")

    gate, provider = _hooked(world), ScriptedProvider()
    gate.after_dispatch = lose_the_answer

    with pytest.raises(ConnectionError, match="got lost"):
        await world.client(provider, gate=gate).ask(world.request())

    assert provider.requests == []
    assert await world.statuses() == ["dispatched"]
    assert await world.money() == (IN_FULL, NOTHING)


async def test_without_the_lock_of_the_run_nothing_is_sent(world: LlmWorld) -> None:
    """The connection that holds it breaks while the money is reserved. From then
    on somebody else could have counted the same tokens."""

    async def cut() -> None:
        await world.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_locks "
            "WHERE locktype = 'advisory' AND granted"
        )

    gate, provider = _hooked(world), ScriptedProvider()
    gate.after_reserve = cut

    # Which one depends on how far the driver has noticed.
    with pytest.raises(SQLAlchemyError):
        await world.client(provider, gate=gate).ask(world.request())

    await _was_released(world, provider)


# --- What comes back ----------------------------------------------------------------


def _caused_by(error: BaseException, cause: BaseException) -> BaseException:
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("error", "outcome", "http_status"),
    [
        (ProviderHttpError(400), LlmOutcome.HTTP_ERROR, 400),
        (ProviderHttpError(429), LlmOutcome.HTTP_ERROR, 429),
        (ProviderHttpError(500), LlmOutcome.HTTP_ERROR, 500),
        (TimeoutError(), LlmOutcome.TIMEOUT, None),
        (httpx.ReadTimeout("x"), LlmOutcome.TIMEOUT, None),
        (httpx.ConnectTimeout("x"), LlmOutcome.TIMEOUT, None),
        (
            _caused_by(RuntimeError("sdk"), httpx.ReadTimeout("x")),
            LlmOutcome.TIMEOUT,
            None,
        ),
        (httpx.ReadError("x"), LlmOutcome.CONNECTION_LOST, None),
        (httpx.RemoteProtocolError("x"), LlmOutcome.CONNECTION_LOST, None),
        # A refused connection, but not of the HTTP library: no proof.
        (ConnectionRefusedError(), LlmOutcome.CONNECTION_LOST, None),
        (ValueError("x"), LlmOutcome.UNUSABLE, None),
    ],
    ids=repr,
)
async def test_an_error_is_charged_in_full_and_never_tried_again(
    world: LlmWorld, error: BaseException, outcome: LlmOutcome, http_status: int | None
) -> None:
    provider = failing(error)

    result = await world.client(provider).ask(world.request())

    assert result == LlmFailure(outcome)
    assert len(provider.requests) == 1
    assert await world.statuses() == ["settled_unknown"]
    assert await world.money() == (NOTHING, IN_FULL)
    [entry] = await world.ledger()
    assert (entry.outcome, entry.http_status) == (outcome.value, http_status)


@pytest.fixture
def closed_port(http_mock: respx.MockRouter) -> Iterator[int]:
    """Taken, so nobody else gets it, but nobody listens."""
    http_mock.route(host="127.0.0.1").pass_through()
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        yield int(taken.getsockname()[1])


async def test_a_connection_that_was_refused_costs_nothing(
    world: LlmWorld, closed_port: int
) -> None:
    """With the real HTTP library, so the error is a real one."""

    async def post(request: ProviderRequest) -> ProviderAnswer:
        async with httpx.AsyncClient(trust_env=False, timeout=20) as http:
            await http.post(f"http://127.0.0.1:{closed_port}/", content=b"x")
        raise AssertionError("somebody answered")

    result = await world.client(ScriptedProvider(post)).ask(world.request())

    assert result == LlmFailure(LlmOutcome.NEVER_CONNECTED)
    assert await world.statuses() == ["not_charged"]
    assert await world.money() == (NOTHING, NOTHING)
    [entry] = await world.ledger()
    assert entry.outcome == "never_connected"


async def test_a_refusal_behind_something_ambiguous_is_charged(
    world: LlmWorld,
) -> None:
    reason = _caused_by(TimeoutError(), ConnectionRefusedError())
    error = _caused_by(httpcore.ConnectError("x"), reason)

    await world.client(failing(error)).ask(world.request())

    assert await world.statuses() == ["settled_unknown"]


async def test_a_call_has_a_time_limit(world: LlmWorld) -> None:
    provider = HangingProvider()
    client = world.client(provider, call_timeout=timedelta(milliseconds=50))

    result = await asyncio.wait_for(client.ask(world.request()), 10)

    assert result == LlmFailure(LlmOutcome.TIMEOUT)
    assert provider.count == 1
    assert await world.statuses() == ["settled_unknown"]
    assert await world.money() == (NOTHING, IN_FULL)


async def test_an_answer_without_usage_is_charged_in_full(world: LlmWorld) -> None:
    assert await world.client(answering(usage=None)).ask(world.request()) == REAL

    assert await world.statuses() == ["settled_unknown"]
    assert await world.money() == (NOTHING, IN_FULL)
    assert not await world.stopped()


@pytest.mark.parametrize(
    "usage",
    [
        ReportedUsage(0, 0, 0, 1),
        ReportedUsage(100, 101, 0, 1),
        ReportedUsage(-1, 0, 0, 1),
        ReportedUsage("100", 0, 0, 1),
        ReportedUsage(100, None, 0, 1),
        ReportedUsage(100, 0, 0, 1.5),
        ReportedUsage(True, 0, 0, 1),
        # Not our type at all, whatever it says.
        {"input_tokens": 100},
        "100 tokens",
    ],
    ids=repr,
)
async def test_impossible_usage_is_charged_in_full_and_stops_everything(
    world: LlmWorld, usage: Any
) -> None:
    client = world.client(answering(usage=usage))

    assert await client.ask(world.request()) == LlmFailure(LlmOutcome.UNUSABLE)

    assert await world.statuses() == ["settled_unknown"]
    assert await world.money() == (NOTHING, IN_FULL)
    assert await world.stopped()
    assert await client.ask(world.request()) is LlmRefusal.BUDGET


async def test_more_used_than_reserved_is_recorded_and_stops_everything(
    world: LlmWorld,
) -> None:
    client = world.client(answering(usage=ReportedUsage(100, 0, 0, 5_000)))

    # It is paid for, so it may be used.
    assert await client.ask(world.request()) == REAL

    assert await world.money() == (NOTHING, Decimal("0.0402"))
    assert await world.stopped()
    assert await client.ask(world.request()) is LlmRefusal.BUDGET


@pytest.mark.parametrize("text", [ANSWER, ""])
async def test_an_answer_that_was_cut_off_says_so(world: LlmWorld, text: str) -> None:
    client = world.client(answering(text=text, truncated=True))

    result = await client.ask(world.request())

    assert result == LlmAnswer(text=text, truncated=True, simulated=False)
    assert await world.money() == (NOTHING, USAGE_COST)
    [entry] = await world.ledger()
    assert entry.outcome == "truncated"


@pytest.mark.parametrize("text", ["", " \n", None, 7])
async def test_an_answer_without_text_is_unusable_and_costs_what_it_used(
    world: LlmWorld, text: Any
) -> None:
    # Cut off or not: what is no text at all is never handed on as an answer.
    cut_off = not isinstance(text, str)
    provider = answering(text=text, truncated=cut_off)
    result = await world.client(provider).ask(world.request())

    assert result == LlmFailure(LlmOutcome.UNUSABLE)
    assert await world.statuses() == ["settled"]
    assert await world.money() == (NOTHING, USAGE_COST)


async def test_something_else_than_an_answer_is_charged_in_full(
    world: LlmWorld,
) -> None:
    async def nonsense(request: ProviderRequest) -> Any:
        return {"text": ANSWER}

    result = await world.client(ScriptedProvider(nonsense)).ask(world.request())

    assert result == LlmFailure(LlmOutcome.UNUSABLE)
    assert await world.statuses() == ["settled_unknown"]


# --- Cancelled ----------------------------------------------------------------------


async def test_cancelled_while_the_money_is_reserved(world: LlmWorld) -> None:
    provider = ScriptedProvider()
    client = world.client(provider)
    async with _holding(world, "LOCK TABLE budget_periods IN EXCLUSIVE MODE"):
        task = asyncio.create_task(client.ask(world.request()))
        await _until_waiting(world)
        await _cancel(task)

    assert provider.requests == []
    await _nothing_happened(world)


async def test_cancelled_during_the_dispatch(world: LlmWorld) -> None:
    gate, provider = _hooked(world), ScriptedProvider()
    async with world.factory() as stopping:

        async def begin_a_stop() -> None:
            await stopping.execute(text(_STOP))

        gate.before_dispatch = begin_a_stop
        task = asyncio.create_task(
            world.client(provider, gate=gate).ask(world.request())
        )
        await _until_waiting(world)
        await _cancel(task)
        await stopping.rollback()

    await _was_released(world, provider)


async def test_cancelled_during_the_call(world: LlmWorld) -> None:
    provider = HangingProvider()
    task = asyncio.create_task(world.client(provider).ask(world.request()))
    await asyncio.wait_for(provider.asked.wait(), 10)

    await _cancel(task)

    assert provider.count == 1
    assert await world.statuses() == ["settled_unknown"]
    assert await world.money() == (NOTHING, IN_FULL)
    [entry] = await world.ledger()
    assert entry.outcome == "connection_lost"


async def test_cancelled_while_the_answer_is_settled(world: LlmWorld) -> None:
    async with world.factory() as holding:

        async def script(request: ProviderRequest) -> ProviderAnswer:
            await holding.execute(text("SELECT id FROM budget_periods FOR UPDATE"))
            return answer()

        provider = ScriptedProvider(script)
        task = asyncio.create_task(world.client(provider).ask(world.request()))
        await _until_waiting(world)
        await _cancel(task)
        await holding.rollback()

    # Not stored, but known, and nothing else is sent until it is.
    [row] = await world.reservations()
    assert row.status == "dispatched"
    assert row.id in world.unsaved
    assert await world.client(provider).ask(world.request()) is LlmRefusal.TRY_AGAIN

    await world.settler().store_unsaved()
    assert await world.statuses() == ["settled"]
    assert await world.money() == (NOTHING, USAGE_COST)
    assert len(provider.requests) == 1


async def test_cancelled_while_the_ledger_is_written(world: LlmWorld) -> None:
    provider = ScriptedProvider()
    async with _holding(world, "LOCK TABLE usage_ledger IN EXCLUSIVE MODE"):
        task = asyncio.create_task(world.client(provider).ask(world.request()))
        await _until_waiting(world)
        await _cancel(task)

    assert await world.statuses() == ["settled"]
    assert await world.money() == (NOTHING, USAGE_COST)
    assert await world.ledger() == []


async def test_a_cancelled_simulation_is_cancelled(
    world: LlmWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    hanging = HangingProvider()
    client = world.client(None, settings={"openai_live": False})
    monkeypatch.setattr(client, "_fake", hanging)
    task = asyncio.create_task(client.ask(world.request()))
    await asyncio.wait_for(hanging.asked.wait(), 10)

    await _cancel(task)

    assert await world.reservations() == []


# --- The database fails afterwards --------------------------------------------------


async def test_a_ledger_that_fails_changes_neither_the_charge_nor_the_answer(
    world: LlmWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*args: Any, **values: Any) -> None:
        raise ConnectionError(ERROR)

    monkeypatch.setattr(client_module, "add_entry", fail)

    assert await world.client(ScriptedProvider()).ask(world.request()) == REAL

    assert await world.statuses() == ["settled"]
    assert await world.money() == (NOTHING, USAGE_COST)
    assert await world.ledger() == []


def _without_a_database(world: LlmWorld) -> BudgetSettler:
    def broken() -> Any:
        raise ConnectionError(ERROR)

    factory: Any = broken
    return BudgetSettler(factory, unsaved=world.unsaved)


async def test_an_answer_that_cannot_be_settled_is_kept_and_given(
    world: LlmWorld,
) -> None:
    provider = ScriptedProvider()
    client = world.client(provider, settler=_without_a_database(world))

    assert await client.ask(world.request()) == REAL

    assert await world.statuses() == ["dispatched"]
    assert await world.money() == (IN_FULL, NOTHING)
    assert len(await world.ledger()) == 1
    # Nothing is sent until it is stored.
    assert await client.ask(world.request()) is LlmRefusal.TRY_AGAIN
    await world.settler().store_unsaved()
    assert await world.money() == (NOTHING, USAGE_COST)
    assert await world.client(provider).ask(world.request()) == REAL


async def test_what_cannot_be_released_is_left_to_the_clean_up(
    world: LlmWorld,
) -> None:
    async def off() -> None:
        await world.execute(_AI_OFF)

    gate, provider = _hooked(world), ScriptedProvider()
    gate.after_reserve = off
    client = world.client(provider, gate=gate, settler=_without_a_database(world))

    assert await client.ask(world.request()) is LlmRefusal.NOT_AUTHORIZED

    assert provider.requests == []
    assert await world.statuses() == ["reserved"]


# --- No content anywhere ------------------------------------------------------------


@pytest.fixture
def logs() -> io.StringIO:
    """Everything that is logged, as it would be in production."""
    stream = io.StringIO()
    configure_logging("DEBUG", "json", stream=stream)
    return stream


async def _tables(world: LlmWorld) -> str:
    everything = ""
    for table in APP_TABLES:
        rows = await world.rows(f"SELECT t::text AS line FROM {table} t")  # noqa: S608
        everything += "\n".join(row.line for row in rows)
    return everything


@pytest.mark.parametrize(
    ("provider", "settings"),
    [
        (ScriptedProvider(), {}),
        (ScriptedProvider(), {"openai_live": False}),
        (ScriptedProvider(), {"llm_max_input_tokens_per_call": 1}),
        (failing(RuntimeError(ERROR)), {}),
        (failing(httpx.ReadError(f"{ERROR} {CONTENT}")), {}),
        (failing(_caused_by(ProviderHttpError(400), ValueError(ERROR))), {}),
        (answering(usage=None), {}),
        (answering(usage=ReportedUsage(ANSWER, CONTENT, ERROR, None)), {}),
        (answering(usage=ReportedUsage(100, 0, 0, 5_000)), {}),
        (answering(text=""), {}),
    ],
)
async def test_nothing_of_a_call_is_logged_or_stored(
    world: LlmWorld,
    logs: io.StringIO,
    provider: Provider,
    settings: dict[str, Any],
) -> None:
    result = await world.client(provider, settings=settings).ask(world.request())

    assert str(world.run_id) in logs.getvalue()
    for place in (logs.getvalue(), repr(result), await _tables(world)):
        for marker in MARKERS:
            assert marker not in place


@pytest.mark.parametrize("broken", ["ledger", "settler"])
async def test_nothing_is_logged_when_the_database_fails(
    world: LlmWorld, logs: io.StringIO, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    settler = None
    if broken == "settler":
        settler = _without_a_database(world)
    else:

        async def fail(*args: Any, **values: Any) -> None:
            raise ConnectionError(ERROR)

        monkeypatch.setattr(client_module, "add_entry", fail)

    await world.client(ScriptedProvider(), settler=settler).ask(world.request())

    written = logs.getvalue()
    assert "ConnectionError" in written
    for marker in MARKERS:
        assert marker not in written


async def test_an_exception_of_the_client_carries_nothing(
    world: LlmWorld, logs: io.StringIO
) -> None:
    """Settling is cancelled after the provider failed with a talkative error.
    What reaches the caller must not have that one in its chain."""
    async with world.factory() as holding:

        async def script(request: ProviderRequest) -> ProviderAnswer:
            await holding.execute(text("SELECT id FROM budget_periods FOR UPDATE"))
            raise RuntimeError(f"{ERROR} {request.content}")

        client = world.client(ScriptedProvider(script))
        task = asyncio.create_task(client.ask(world.request()))
        await _until_waiting(world)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as caught:
            await asyncio.wait_for(task, 10)
        await holding.rollback()

    shown = "".join(traceback.format_exception(caught.value)) + logs.getvalue()
    # The names are in the source lines of this file; the values must not be.
    for marker in MARKERS:
        assert marker not in shown


async def test_the_objects_do_not_show_their_content(world: LlmWorld) -> None:
    provider = ScriptedProvider()
    request = world.request()
    client = world.client(provider)
    result = await client.ask(request)
    sent = client_module._Sent(answer(), RuntimeError(ERROR), 1)

    shown = f"{request!r} {provider.requests!r} {result!r} {client!r} {sent!r}"

    for marker in MARKERS:
        assert marker not in shown


@pytest.mark.parametrize("status", [99, 600, "500", True, None])
def test_an_http_error_carries_a_status_and_nothing_else(status: Any) -> None:
    assert ProviderHttpError(503).args == (503,)
    with pytest.raises(ValueError, match="not an HTTP status"):
        ProviderHttpError(status)


# --- The queries --------------------------------------------------------------------


class _Pretender(SystemContext):
    pass


@pytest.mark.parametrize("ctx", [None, "llm", _Pretender("llm")])
async def test_only_the_system_may_ask(ctx: Any) -> None:
    # No session: the question about the context comes first.
    session: Any = None
    for ask in (
        usage_ledger.lock_run_tokens(session, ctx, 1),
        usage_ledger.tokens_of_run(session, ctx, 1),
        usage_ledger.add_entry(
            session,
            ctx,
            reservation_id=None,
            repository_id=1,
            review_run_id=1,
            provider=LlmProvider.FAKE,
            model=TEST_MODEL,
            task=LlmTask.REVIEW,
            reasoning_effort="low",
            outcome=LlmOutcome.ANSWERED,
            http_status=None,
            duration_ms=1,
        ),
    ):
        with pytest.raises(TypeError, match="a SystemContext is required"):
            await ask


def test_the_usual_answer_of_the_tests_fits_into_what_is_reserved() -> None:
    """Otherwise every test here would end with the emergency stop."""
    assert isinstance(USAGE.input_tokens, int)
    assert USAGE.input_tokens < MEASURED


# --- Tools and turns ----------------------------------------------------------------

ITEMS = f'["{ANSWER}"]'
EARLIER = EarlierAnswer(ITEMS, (CALL.call_id,), 100)
ASKS = LlmAnswer(
    "", truncated=False, simulated=False, tool_calls=(CALL,), earlier=EARLIER
)
PARTS: dict[str, Any] = {
    "tools": (TOOL,),
    "output": OutputSchema("findings", SCHEMA),
    "turns": (Turn(EARLIER, (ToolResult(CALL.call_id, CONTENT),)),),
}
ALL_MEASURED = max_input_tokens(INSTRUCTIONS, CONTENT, **PARTS)


def _asking(**changes: Any) -> ScriptedProvider:
    return answering(**{"text": "", "tool_calls": (CALL,), "items": ITEMS, **changes})


async def test_an_answer_that_only_asks_for_tools_is_an_answer(world: LlmWorld) -> None:
    assert await world.client(_asking()).ask(world.request()) == ASKS

    assert await world.statuses() == ["settled"]
    assert await world.money() == (NOTHING, USAGE_COST)
    (entry,) = await world.ledger()
    assert entry.outcome == LlmOutcome.ANSWERED


async def test_without_usage_the_limit_stands_for_what_was_written(
    world: LlmWorld,
) -> None:
    result = await world.client(_asking(usage=None)).ask(world.request())

    assert isinstance(result, LlmAnswer)
    assert result.earlier is not None
    assert result.earlier.output_tokens == MAX_OUTPUT
    assert await world.money() == (NOTHING, IN_FULL)


async def test_a_cut_answer_never_has_tool_calls(world: LlmWorld) -> None:
    provider = _asking(text=ANSWER, truncated=True)
    result = await world.client(provider).ask(world.request())
    assert result == LlmAnswer(ANSWER, truncated=True, simulated=False)


async def test_tool_calls_that_cannot_be_continued_are_unusable(
    world: LlmWorld,
) -> None:
    result = await world.client(_asking(items=None)).ask(world.request())

    assert result == LlmFailure(LlmOutcome.UNUSABLE)
    assert await world.money() == (NOTHING, USAGE_COST)


async def test_tools_schema_and_turns_are_sent_and_reserved_for(
    world: LlmWorld,
) -> None:
    provider = answering(usage=None)

    assert await world.client(provider).ask(world.request(**PARTS)) == REAL

    (sent,) = provider.requests
    assert {name: getattr(sent, name) for name in PARTS} == PARTS
    in_full = Decimal(ALL_MEASURED * 3 + MAX_OUTPUT * 8) / 1_000_000
    assert await world.money() == (NOTHING, in_full)


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("part", list(PARTS))
async def test_every_part_counts_for_the_limit_of_a_call(
    world: LlmWorld, part: str, live: bool
) -> None:
    provider = ScriptedProvider()
    one = {part: PARTS[part]}
    exact = max_input_tokens(INSTRUCTIONS, CONTENT, **one)

    async def ask(limit: int) -> LlmResult:
        settings = {"openai_live": live, "llm_max_input_tokens_per_call": limit}
        client = world.client(provider, settings=settings)
        return await client.ask(world.request(**one))

    assert await ask(exact - 1) is LlmRefusal.INPUT_TOO_LARGE
    await _nothing_happened(world)
    assert await ask(exact) == (REAL if live else FAKE)


async def test_half_a_character_in_a_result_is_refused_before_it_costs(
    world: LlmWorld,
) -> None:
    provider = ScriptedProvider()
    turn = Turn(EARLIER, (ToolResult(CALL.call_id, "\ud800"),))

    result = await world.client(provider).ask(world.request(turns=(turn,)))

    assert result is LlmRefusal.INPUT_NOT_TEXT
    assert provider.requests == []
    await _nothing_happened(world)


async def test_a_scripted_simulation_is_still_a_simulation(world: LlmWorld) -> None:
    fake = FakeProvider([(CALL,), ANSWER])
    client = world.client(None, settings={"openai_live": False}, fake_provider=fake)

    first = await client.ask(world.request(tools=(TOOL,)))
    assert isinstance(first, LlmAnswer)
    assert (first.simulated, first.text, first.tool_calls) == (True, "", (CALL,))
    assert first.earlier is not None
    turn = Turn(first.earlier, (ToolResult(CALL.call_id, CONTENT),))

    second = await client.ask(world.request(tools=(TOOL,), turns=(turn,)))
    assert second == LlmAnswer(ANSWER, truncated=False, simulated=True)
    # The script is over.
    assert await client.ask(world.request()) == FAKE
    assert await world.reservations() == []


async def test_nothing_of_a_turn_is_logged_or_stored(
    world: LlmWorld, logs: io.StringIO
) -> None:
    result = await world.client(_asking()).ask(world.request(**PARTS))

    assert result == ASKS
    for place in (logs.getvalue(), repr(result), await _tables(world)):
        for marker in MARKERS:
            assert marker not in place


# --- The real SDK below the client --------------------------------------------------


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (httpx2.ReadTimeout("x"), LlmOutcome.TIMEOUT),
        (httpcore2.ConnectTimeout("x"), LlmOutcome.TIMEOUT),
        (httpx2.RemoteProtocolError("x"), LlmOutcome.CONNECTION_LOST),
        (httpcore2.ReadError("x"), LlmOutcome.CONNECTION_LOST),
        # Without its reason a connect error proves nothing.
        (httpx2.ConnectError("x"), LlmOutcome.CONNECTION_LOST),
    ],
    ids=repr,
)
async def test_an_error_of_the_sdk_is_recognised_and_charged_in_full(
    world: LlmWorld, error: Exception, outcome: LlmOutcome
) -> None:
    def fail(_: httpx2.Request) -> httpx2.Response:
        raise error

    provider = OpenAIProvider(SecretStr(API_KEY), transport=httpx2.MockTransport(fail))

    result = await world.client(provider).ask(world.request())

    assert result == LlmFailure(outcome)
    assert await world.money() == (NOTHING, IN_FULL)


async def test_a_refused_connection_below_the_sdk_costs_nothing(
    world: LlmWorld,
) -> None:
    with socket.socket() as taken:
        # Taken, so nobody else gets it, but nobody listens.
        taken.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{taken.getsockname()[1]}/v1"
        provider = OpenAIProvider(SecretStr(API_KEY), base_url=address)
        result = await world.client(provider).ask(world.request())

    assert result == LlmFailure(LlmOutcome.NEVER_CONNECTED)
    assert await world.money() == (NOTHING, NOTHING)
    assert await world.statuses() == ["not_charged"]


@pytest.mark.parametrize("tier", ["priority", "default"])
async def test_an_answer_of_another_tier_stops_everything(
    world: LlmWorld, tier: str
) -> None:
    """Its price is not in the table, so nobody knows what it did cost."""
    details = {"cached_tokens": 0, "cache_write_tokens": 0}
    answered = {
        "status": "completed",
        "service_tier": tier,
        "output": [
            {"type": "message", "content": [{"type": "output_text", "text": ANSWER}]}
        ],
        "usage": {
            "input_tokens": 100,
            "input_tokens_details": details,
            "output_tokens": 100,
        },
    }
    transport = httpx2.MockTransport(lambda _: httpx2.Response(200, json=answered))
    provider = OpenAIProvider(SecretStr(API_KEY), transport=transport)
    client = world.client(provider)

    result = await client.ask(world.request())

    if tier == "default":
        assert result == REAL
        assert await world.money() == (NOTHING, USAGE_COST)
    else:
        assert result == LlmFailure(LlmOutcome.UNUSABLE)
        assert await world.money() == (NOTHING, IN_FULL)
        assert await client.ask(world.request()) is LlmRefusal.BUDGET
