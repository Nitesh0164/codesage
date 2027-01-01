"""Reserve, send, settle and clean up, against each other.

The parts have their own tests. Here every call goes through the real services
with real commits, like several workers would do it, and in the end the books
have to be right whatever happened in between. The size of the budget of the
formal test (50 at once) comes in Phase 4.4.
"""

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from decimal import Decimal
from itertools import cycle
from typing import Any, NamedTuple

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session
from structlog.testing import capture_logs

from app.core.config import Settings
from app.core.money import TokenUsage
from app.jobs.budget import (
    BUDGET_SETTLER,
    UNSAVED_ANSWERS,
    keep_storing,
    store_before_the_end,
)
from app.jobs.review_worker import shutdown, startup
from app.repositories.budgets import BudgetLimits
from app.services.budget import (
    CleanUp,
    Closed,
    Dispatch,
    Refusal,
    Reserved,
    UnsavedAnswers,
)
from app.services.budget_reserve import BudgetGate
from app.services.budget_settle import BudgetSettler
from support.accounts import SessionFactory
from support.budget import ACCOUNT, TEST_MODEL, WORST_CASE, insert_price

SettingsFactory = Callable[..., Settings]

NOTHING = Decimal(0)
PLENTY = Decimal(1000)
# A tenth of what is reserved, at the price of the tests: 100 in, 100 out.
SMALL = TokenUsage(100, 0, 0, 100)
SMALL_COST = Decimal("0.001")
# More output than the call was allowed to have.
TOO_MUCH = TokenUsage(1_000, 0, 0, 5_000)


class Worker(NamedTuple):
    """One process. Nothing is shared with another one but the database."""

    gate: BudgetGate
    settler: BudgetSettler


class World(NamedTuple):
    factory: SessionFactory
    repository: int

    def worker(self, limit: Decimal = PLENTY) -> Worker:
        limits = BudgetLimits(
            global_day=PLENTY, global_month=PLENTY, account_month=limit
        )
        unsaved = UnsavedAnswers()
        return Worker(
            BudgetGate(self.factory, limits=limits, unsaved=unsaved),
            BudgetSettler(self.factory, unsaved=unsaved),
        )

    async def execute(self, statement: str) -> None:
        async with self.factory() as session, session.begin():
            await session.execute(text(statement))

    async def rows(self, statement: str) -> list[Any]:
        async with self.factory() as session:
            return list((await session.execute(text(statement))).all())

    async def amounts(self) -> set[tuple[Decimal, Decimal]]:
        """(reserved, spent). One pair: all three budgets agree."""
        rows = await self.rows("SELECT reserved_usd, spent_usd FROM budget_periods")
        assert len(rows) == 3
        return {(row.reserved_usd, row.spent_usd) for row in rows}

    async def statuses(self) -> list[str]:
        rows = await self.rows("SELECT status FROM budget_reservations ORDER BY id")
        return [row.status for row in rows]

    async def stop_reason(self) -> str | None:
        [row] = await self.rows(
            "SELECT ai_emergency_stop, ai_emergency_stop_reason FROM app_settings"
        )
        return row.ai_emergency_stop_reason if row.ai_emergency_stop else None

    async def time_passes(self, minutes: int) -> None:
        """Moves the reservations into the past instead of waiting. Their times
        are final, so this one change is made without the triggers."""
        async with self.factory() as session, session.begin():
            await session.execute(text("SET LOCAL session_replication_role = replica"))
            await session.execute(
                text(
                    "UPDATE budget_reservations SET "
                    "created_at = created_at - make_interval(mins => :minutes), "
                    "dispatched_at = dispatched_at - make_interval(mins => :minutes), "
                    "expires_at = expires_at - make_interval(mins => :minutes)"
                ),
                {"minutes": minutes},
            )


@pytest.fixture
async def world(committing_sessions: SessionFactory) -> World:
    async with committing_sessions() as session, session.begin():
        await insert_price(session)
        installation = await session.scalar(
            text(
                "INSERT INTO installations (github_installation_id, account_id, "
                "account_login, account_type, repository_selection, "
                "github_updated_at) VALUES (4242, :account, 'someone', 'User', "
                "'all', now()) RETURNING id"
            ),
            {"account": ACCOUNT},
        )
        repository = await session.scalar(
            text(
                "INSERT INTO repositories (github_repository_id, installation_id, "
                "full_name, private, access_github_at, access_received_at) VALUES "
                "(701, :installation, 'someone/x', true, now(), now()) RETURNING id"
            ),
            {"installation": installation},
        )
    assert repository is not None
    return World(committing_sessions, repository)


async def _ask(world: World, worker: Worker) -> Reserved | Refusal:
    return await worker.gate.reserve(
        repository_id=world.repository,
        model=TEST_MODEL,
        input_tokens=1_000,
        max_output_tokens=1_000,
    )


async def _reserve(world: World, worker: Worker) -> int:
    answer = await _ask(world, worker)
    assert isinstance(answer, Reserved), answer
    assert answer.amount_usd == WORST_CASE
    return answer.reservation_id


async def _send(world: World, worker: Worker) -> int:
    reservation_id = await _reserve(world, worker)
    assert await worker.gate.dispatch(reservation_id) is Dispatch.GO
    return reservation_id


# --- A worker crashes ---------------------------------------------------------------


async def test_a_crash_before_sending_costs_nothing(world: World) -> None:
    crashed, other = world.worker(), world.worker()
    reservation_id = await _reserve(world, crashed)

    # Not yet: it could still be about to send.
    assert await other.settler.clean_up() == CleanUp(0, 0, 0)
    await world.time_passes(11)
    assert await other.settler.clean_up() == CleanUp(1, 0, 0)

    assert await world.amounts() == {(NOTHING, NOTHING)}
    # It was not dead, only slow. It may not send any more.
    assert await crashed.gate.dispatch(reservation_id) is Dispatch.NOT_RESERVED


async def test_a_crash_after_sending_is_charged_in_full(world: World) -> None:
    crashed, other = world.worker(limit=WORST_CASE), world.worker(limit=WORST_CASE)
    reservation_id = await _send(world, crashed)

    await world.time_passes(11)
    # Expired, but the call may still be under way.
    assert await other.settler.clean_up() == CleanUp(0, 0, 0)
    assert await world.amounts() == {(WORST_CASE, NOTHING)}
    await world.time_passes(5)
    assert await other.settler.clean_up() == CleanUp(0, 1, 0)

    assert await world.amounts() == {(NOTHING, WORST_CASE)}
    # The money counts as gone, also for the next call.
    assert await _ask(world, other) is Refusal.ACCOUNT_MONTH
    # Not dead, only slow: the real cost was lower, and it stays as it is.
    late = await crashed.settler.settle(reservation_id, SMALL)
    assert late is Closed.ALREADY_CLOSED
    assert await world.amounts() == {(NOTHING, WORST_CASE)}
    assert await world.stop_reason() is None


# --- The database fails while an answer is stored ------------------------------------


@contextmanager
def _commit_fails(problem: BaseException) -> Iterator[None]:
    def fail(session: Session) -> None:
        raise problem

    event.listen(Session, "before_commit", fail)
    try:
        yield
    finally:
        event.remove(Session, "before_commit", fail)


@pytest.mark.parametrize(
    "problem", [OSError("gone"), asyncio.CancelledError()], ids=["database", "timeout"]
)
@pytest.mark.parametrize("usage", [TOO_MUCH, None], ids=["overrun", "unusable"])
async def test_an_answer_that_could_not_be_stored_is_not_forgotten(
    world: World, problem: BaseException, usage: TokenUsage | None
) -> None:
    worker = world.worker()
    waiting = await _reserve(world, worker)
    answered = await _send(world, worker)

    with _commit_fails(problem), pytest.raises(type(problem)):
        if usage is None:
            await worker.settler.charge_unusable_usage(answered)
        else:
            await worker.settler.settle(answered, usage)

    # The database works again and knows nothing. This process does.
    assert await world.stop_reason() is None
    assert await _ask(world, worker) is Refusal.UNSAVED_ANSWER
    assert await worker.gate.dispatch(waiting) is Dispatch.UNSAVED_ANSWER
    assert await world.statuses() == ["reserved", "dispatched"]

    # Still broken: it is kept, and nothing is sent.
    with _commit_fails(OSError("gone")), pytest.raises(OSError, match="gone"):
        await worker.settler.clean_up()
    assert await _ask(world, worker) is Refusal.UNSAVED_ANSWER

    # Even if the whole grace is over by then: the real cost, not the lower one.
    await world.time_passes(16)
    await worker.settler.clean_up()

    assert await world.stop_reason() is not None
    assert await world.statuses() == [
        "released",
        "settled_unknown" if usage is None else "settled",
    ]
    [(reserved, spent)] = await world.amounts()
    assert reserved == NOTHING
    assert spent == WORST_CASE if usage is None else spent > WORST_CASE
    # From here on it is the stop that keeps everything in.
    assert await _ask(world, worker) is Refusal.EMERGENCY_STOP


async def test_an_ordinary_answer_is_stored_later_and_work_goes_on(
    world: World,
) -> None:
    worker = world.worker()
    answered = await _send(world, worker)
    with _commit_fails(OSError("gone")), pytest.raises(OSError, match="gone"):
        await worker.settler.settle(answered, SMALL)

    assert await worker.settler.clean_up() == CleanUp(0, 0, 0)

    assert await world.amounts() == {(NOTHING, SMALL_COST)}
    assert await world.stop_reason() is None
    await _send(world, worker)


async def _kept(world: World, usage: TokenUsage) -> tuple[Worker, int]:
    """A worker that got this answer and could not store it."""
    worker = world.worker()
    answered = await _send(world, worker)
    with _commit_fails(OSError("gone")), pytest.raises(OSError, match="gone"):
        await worker.settler.settle(answered, usage)
    return worker, answered


async def test_what_is_kept_is_on_record_in_the_log(world: World) -> None:
    with capture_logs() as lines:
        _, answered = await _kept(world, TOO_MUCH)

    assert lines[-1] == {
        "event": "budget_answer_kept",
        "log_level": "error",
        "reservation_id": answered,
        "used_input_tokens": 1_000,
        "used_cached_input_tokens": 0,
        "used_cache_write_tokens": 0,
        "used_output_tokens": 5_000,
    }


async def test_another_worker_was_faster_and_charged_the_lower_amount(
    world: World,
) -> None:
    worker, _ = await _kept(world, TOO_MUCH)
    await world.time_passes(16)
    assert await world.worker().settler.clean_up() == CleanUp(0, 1, 0)
    assert await world.stop_reason() is None

    await worker.settler.store_unsaved()

    # What is closed stays closed, so a person has to look.
    assert await world.amounts() == {(NOTHING, WORST_CASE)}
    assert await world.stop_reason() is not None


async def test_an_answer_that_was_stored_after_all_is_harmless(world: World) -> None:
    worker = world.worker()
    answered = await _send(world, worker)

    def lose_the_answer(session: Session) -> None:
        raise OSError("gone")

    event.listen(Session, "after_commit", lose_the_answer)
    try:
        with pytest.raises(OSError, match="gone"):
            await worker.settler.settle(answered, SMALL)
    finally:
        event.remove(Session, "after_commit", lose_the_answer)
    assert await world.statuses() == ["settled"]
    assert await _ask(world, worker) is Refusal.UNSAVED_ANSWER

    await worker.settler.store_unsaved()

    assert await world.amounts() == {(NOTHING, SMALL_COST)}
    assert await world.stop_reason() is None
    await _send(world, worker)


async def test_a_cancelled_attempt_to_store_it_keeps_it(world: World) -> None:
    worker, _ = await _kept(world, SMALL)

    with (
        _commit_fails(asyncio.CancelledError()),
        pytest.raises(asyncio.CancelledError),
    ):
        await worker.settler.clean_up()

    assert await _ask(world, worker) is Refusal.UNSAVED_ANSWER


async def test_an_answer_that_can_never_be_stored_stops_everybody(
    world: World,
) -> None:
    worker, _ = await _kept(world, SMALL)
    # Damaged books: every settlement of this reservation is refused. Nothing
    # in the application can do that, so it is made without the triggers.
    async with world.factory() as session, session.begin():
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        await session.execute(
            text("UPDATE budget_periods SET reserved_usd = reserved_usd + 0.1")
        )
    await world.time_passes(16)

    assert await worker.settler.clean_up() == CleanUp(0, 0, 0)

    assert await _ask(world, world.worker()) is Refusal.EMERGENCY_STOP
    assert "cannot be stored" in str(await world.stop_reason())
    # Still known here, and not charged with less behind its back.
    assert await _ask(world, worker) is Refusal.UNSAVED_ANSWER
    assert await world.statuses() == ["dispatched"]


_STOP = (
    "SELECT ai_emergency_stop, ai_emergency_stop_reason, ai_emergency_stopped_at "
    "FROM app_settings"
)


@pytest.mark.parametrize("on_before", [False, True])
async def test_trying_to_store_it_again_does_not_touch_a_stop(
    world: World, on_before: bool
) -> None:
    """It is tried every half minute. A stop that always gets a new time could never be
    lifted, and the reason that was there first may be worth more."""
    worker, _ = await _kept(world, SMALL)
    async with world.factory() as session, session.begin():
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        await session.execute(
            text("UPDATE budget_periods SET reserved_usd = reserved_usd + 0.1")
        )
    if on_before:
        await world.execute(
            "UPDATE app_settings SET ai_emergency_stop = true, "
            "ai_emergency_stop_reason = 'an overrun'"
        )
    else:
        await worker.settler.store_unsaved()
    before = await world.rows(_STOP)
    assert before[0].ai_emergency_stop is True

    with capture_logs() as lines:
        await worker.settler.store_unsaved()
        await worker.settler.store_unsaved()

    assert await world.rows(_STOP) == before
    # The stop says nothing about it, so the error log has to, every time.
    again = [line for line in lines if line["event"] == "budget_answer_still_unsaved"]
    assert [line["log_level"] for line in again] == ["error", "error"]


async def test_a_failure_of_another_job_stops_a_dispatch_under_way(
    world: World,
) -> None:
    unsaved = UnsavedAnswers()
    limits = BudgetLimits(global_day=PLENTY, global_month=PLENTY, account_month=PLENTY)
    gate = BudgetGate(world.factory, limits=limits, unsaved=unsaved)
    reservation_id = await _reserve(world, world.worker())

    def meanwhile(*_: Any) -> None:
        unsaved.keep(999, None)

    event.listen(Session, "after_begin", meanwhile)
    try:
        assert await gate.dispatch(reservation_id) is Dispatch.UNSAVED_ANSWER
    finally:
        event.remove(Session, "after_begin", meanwhile)

    assert await world.statuses() == ["reserved"]


# --- The worker process ---------------------------------------------------------------


async def _started(make_settings: SettingsFactory) -> dict[str, Any]:
    ctx: dict[str, Any] = {"settings": make_settings(), "redis": None}
    await startup(ctx)
    return ctx


async def test_a_worker_that_is_stopped_stores_what_it_kept(
    world: World, make_settings: SettingsFactory
) -> None:
    ctx = await _started(make_settings)
    answered = await _send(world, world.worker())
    with _commit_fails(asyncio.CancelledError()), pytest.raises(asyncio.CancelledError):
        await ctx[BUDGET_SETTLER].settle(answered, TOO_MUCH)
    # The gate will get this one.
    assert ctx[UNSAVED_ANSWERS]
    # It tries again by itself while the worker runs.
    assert ctx["keep_storing"].get_coro().__name__ == "keep_storing"

    await shutdown(ctx)

    assert not ctx[UNSAVED_ANSWERS]
    assert await world.statuses() == ["settled"]
    assert await world.stop_reason() is not None


async def test_a_worker_that_cannot_store_it_still_stops_and_says_so(
    world: World, make_settings: SettingsFactory
) -> None:
    ctx = await _started(make_settings)
    answered = await _send(world, world.worker())
    with capture_logs() as lines, _commit_fails(OSError("gone")):
        with pytest.raises(OSError, match="gone"):
            await ctx[BUDGET_SETTLER].settle(answered, SMALL)
        await shutdown(ctx)

    assert lines[-1] == {
        "event": "budget_answer_lost",
        "log_level": "error",
        "reservation_id": answered,
    }


async def test_the_last_try_does_not_hold_up_the_end() -> None:
    class Stuck:
        async def store_unsaved(self) -> None:
            await asyncio.Event().wait()

    unsaved = UnsavedAnswers()
    unsaved.keep(7, None)
    with capture_logs() as lines:
        await store_before_the_end(Stuck(), unsaved, seconds=0.01)  # type: ignore[arg-type]

    assert [line["event"] for line in lines] == [
        "budget_last_try_timed_out",
        "budget_answer_lost",
    ]


async def test_a_try_that_hangs_is_not_the_last_one() -> None:
    tries: list[int] = []
    twice = asyncio.Event()

    class Hangs:
        async def store_unsaved(self) -> None:
            tries.append(1)
            if len(tries) == 2:
                twice.set()
            await asyncio.Event().wait()

    storing = asyncio.create_task(
        keep_storing(Hangs(), pause=0, seconds=0.01)  # type: ignore[arg-type]
    )
    try:
        await asyncio.wait_for(twice.wait(), 5)
    finally:
        storing.cancel()


async def test_storing_ends_whenever_it_is_cancelled() -> None:
    """A cancellation that is lost would keep the worker from ever stopping."""

    class Quick:
        async def store_unsaved(self) -> None:
            await asyncio.sleep(0)

    for steps in range(1, 25):
        storing = asyncio.create_task(
            keep_storing(Quick(), pause=0)  # type: ignore[arg-type]
        )
        for _ in range(steps):
            await asyncio.sleep(0)
        storing.cancel()
        await asyncio.wait([storing], timeout=1)
        ended = storing.cancelled()
        while not storing.done():  # So a failure here does not hang the run.
            storing.cancel()
            await asyncio.sleep(0)
        assert ended, f"still running after {steps} steps"


async def test_each_process_goes_on_storing_what_it_kept(world: World) -> None:
    worker, _ = await _kept(world, SMALL)
    storing = asyncio.create_task(keep_storing(worker.settler, pause=0.01))
    try:
        for _ in range(500):
            if await world.statuses() == ["settled"]:
                break
            await asyncio.sleep(0.01)
    finally:
        storing.cancel()

    assert await world.statuses() == ["settled"]


# --- Two want the same reservation --------------------------------------------------


async def test_of_sending_and_releasing_exactly_one_happens(world: World) -> None:
    one, other = world.worker(), world.worker()
    for turn in range(10):
        reservation_id = await _reserve(world, one)
        send = one.gate.dispatch(reservation_id)
        release = other.settler.release(reservation_id)
        # The one that starts first often wins, so they take turns.
        if turn % 2:
            sent, released = await asyncio.gather(send, release)
        else:
            released, sent = await asyncio.gather(release, send)

        assert (sent, released) in {
            (Dispatch.GO, Closed.NOT_POSSIBLE),
            (Dispatch.NOT_RESERVED, Closed.RELEASED),
        }
        if sent is Dispatch.GO:
            await one.settler.charge_in_full(reservation_id)

    [(reserved, spent)] = await world.amounts()
    assert reserved == NOTHING
    assert spent == WORST_CASE * (await world.statuses()).count("settled_unknown")


async def test_what_is_cleaned_up_is_never_sent_as_well(world: World) -> None:
    worker, other = world.worker(), world.worker()
    waiting = [await _reserve(world, worker) for _ in range(5)]
    await world.time_passes(11)

    report, answers = await asyncio.gather(
        other.settler.clean_up(),
        asyncio.gather(*(worker.gate.dispatch(one) for one in waiting)),
    )

    assert set(answers) <= {Dispatch.EXPIRED, Dispatch.NOT_RESERVED}
    # One that was asked for at that moment is left to the next run.
    rest = await other.settler.clean_up()
    assert report.released + rest.released == 5
    assert await world.statuses() == ["released"] * 5
    assert await world.amounts() == {(NOTHING, NOTHING)}


# --- The emergency stop -------------------------------------------------------------


async def test_a_stop_lets_nothing_out_and_everything_be_closed(world: World) -> None:
    worker = world.worker()
    waiting = await _reserve(world, worker)
    answered = await _send(world, worker)
    lost = await _send(world, worker)

    await world.execute("UPDATE app_settings SET ai_emergency_stop = true")

    assert await _ask(world, worker) is Refusal.EMERGENCY_STOP
    assert await worker.gate.dispatch(waiting) is Dispatch.EMERGENCY_STOP
    assert await worker.settler.release(waiting) is Closed.RELEASED
    assert await worker.settler.settle(answered, SMALL) is Closed.SETTLED
    assert await worker.settler.charge_in_full(lost) is Closed.SETTLED_UNKNOWN
    assert await world.amounts() == {(NOTHING, SMALL_COST + WORST_CASE)}


async def test_an_overrun_beside_new_reservations_stops_them(world: World) -> None:
    worker = world.worker()
    overrun = await _send(world, worker)
    waiting = await _reserve(world, worker)

    settled, *answers = await asyncio.gather(
        worker.settler.settle(overrun, TOO_MUCH),
        *(_ask(world, world.worker()) for _ in range(6)),
    )

    # Nobody was the victim of a deadlock: gather would have raised.
    assert settled is Closed.SETTLED_ABOVE_RESERVATION
    assert all(
        isinstance(answer, Reserved) or answer is Refusal.EMERGENCY_STOP
        for answer in answers
    )
    assert await world.stop_reason() == (
        f"reservation {overrun} used more than was reserved"
    )
    # Neither what waits nor what was reserved in the same moment gets out.
    for reservation in await world.rows(
        "SELECT id FROM budget_reservations WHERE status = 'reserved'"
    ):
        answer = await worker.gate.dispatch(reservation.id)
        assert answer is Dispatch.EMERGENCY_STOP
    assert await worker.settler.release(waiting) is Closed.RELEASED
    # The real cost is on record, not the lower one that was expected.
    [row] = await world.rows(
        "SELECT charged_usd, reserved_usd FROM budget_reservations "
        "WHERE status = 'settled'"
    )
    assert row.charged_usd > row.reserved_usd


# --- Everything at once -------------------------------------------------------------


async def test_whatever_happens_the_books_are_right(world: World) -> None:
    """30 calls of 6 workers, each with another end, and a budget for fewer."""
    limit = 8 * WORST_CASE
    workers = [world.worker(limit) for _ in range(6)]
    ends = cycle(["settle", "unknown", "release", "crash early", "crash late"])

    async def call(worker: Worker, end: str) -> tuple[str, Decimal]:
        answer = await _ask(world, worker)
        if isinstance(answer, Refusal):
            assert answer is Refusal.ACCOUNT_MONTH
            return "refused", NOTHING
        reservation_id = answer.reservation_id
        if end == "release":
            assert await worker.settler.release(reservation_id) is Closed.RELEASED
        elif end != "crash early":
            assert await worker.gate.dispatch(reservation_id) is Dispatch.GO
            if end == "settle":
                closed = await worker.settler.settle(reservation_id, SMALL)
                assert closed is Closed.SETTLED
                return end, SMALL_COST
            if end == "unknown":
                await worker.settler.charge_in_full(reservation_id)
            return end, WORST_CASE
        return end, NOTHING

    async def one_after_the_other(worker: Worker, mine: list[str]) -> list[Any]:
        return [await call(worker, end) for end in mine]

    plans = [[next(ends) for _ in range(5)] for _ in workers]
    done = await asyncio.gather(
        *(one_after_the_other(w, plan) for w, plan in zip(workers, plans, strict=True))
    )
    results = [result for each in done for result in each]
    [(reserved, spent)] = await world.amounts()
    assert reserved + spent <= limit
    # Both happened, or this test would say nothing.
    outcomes = {end for end, _ in results}
    assert {"refused", "settle"} <= outcomes

    await world.time_passes(16)
    report = await workers[0].settler.clean_up()

    crashed = [end for end, _ in results if end.startswith("crash")]
    assert report == CleanUp(
        crashed.count("crash early"), crashed.count("crash late"), 0
    )
    expected = sum((cost for _, cost in results), NOTHING)
    assert await world.amounts() == {(NOTHING, expected)}
    assert expected <= limit
    assert not {"reserved", "dispatched"} & set(await world.statuses())
