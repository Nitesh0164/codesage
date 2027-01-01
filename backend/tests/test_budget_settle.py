"""Closing one reservation (``BudgetSettler``), with sessions that commit.

So every test also passes the check of the books at COMMIT (migration 0011).
The rows are written with plain SQL (``support/budget.py``): the code under
test does not build its own world. The clean-up is in
``test_budget_cleanup.py``.

PRICE per million: input 2, from the cache 1, written to it 3, output 8.
Reserved for 1,000 tokens in and 1,000 out: 0.011.
"""

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable, Coroutine
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, NamedTuple

import httpcore
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from structlog.testing import capture_logs

from app.core.money import TokenUsage
from app.core.no_contact import NoContactProof, prove_no_contact
from app.models import ReservationStatus
from app.repositories import budget_settle as rows
from app.repositories.context import SystemContext
from app.services.budget import DISPATCHED_GRACE, Closed, UnsavedAnswers
from app.services.budget_settle import BudgetSettler
from support.accounts import SessionFactory
from support.budget import (
    ACCOUNT,
    WORST_CASE,
    PeriodIds,
    book,
    insert_period,
    insert_periods,
    insert_price,
    insert_reservation,
    set_state,
)

D = Decimal
_NONE = D(0)


def _usage(plain: int, cached: int, written: int, output: int) -> TokenUsage:
    return TokenUsage(
        input_tokens=plain + cached + written,
        cached_input_tokens=cached,
        cache_write_tokens=written,
        output_tokens=output,
    )


# 1,000 * 2 + 250 * 8 = 4,000 millionths.
USAGE = _usage(1_000, 0, 0, 250)
COST = D("0.004")
# 1,000 * 2 + 2,000 * 8 = 18,000 millionths: more than was reserved.
TOO_MUCH = _usage(1_000, 0, 0, 2_000)
TOO_MUCH_COST = D("0.018")
# One token more than the price is for. By the listed price 0.100009 dollars.
TOO_LONG = _usage(0, 100_001, 0, 1)

_EXCEEDED = "used more than was reserved"
_BEYOND = "was longer than its price is for: it may have cost more"

# How each state is reached.
WAY: dict[str, tuple[str, ...]] = {
    "reserved": (),
    "dispatched": ("dispatched",),
    "released": ("released",),
    "settled": ("dispatched", "settled"),
    "settled_unknown": ("dispatched", "settled_unknown"),
    "not_charged": ("dispatched", "not_charged"),
}


class Row(NamedTuple):
    status: str
    charged: Decimal | None
    # Input, from the cache, written to it, output.
    used: tuple[int | None, ...]
    reason: str | None
    closed: bool


class Books(NamedTuple):
    factory: SessionFactory
    settler: BudgetSettler
    price: int
    periods: PeriodIds

    async def add(self, status: str = "dispatched", **changes: Any) -> int:
        async with self.factory() as session, session.begin():
            made = await insert_reservation(
                session, self.price, self.periods, **changes
            )
            for step in WAY[status]:
                await set_state(session, made, step)
            await book(session, self.periods)
        return made

    async def row(self, reservation_id: int) -> Row:
        async with self.factory() as session:
            found = await session.execute(
                text(
                    "SELECT status, charged_usd, used_input_tokens, "
                    "used_cached_input_tokens, used_cache_write_tokens, "
                    "used_output_tokens, no_charge_reason, closed_at IS NOT NULL "
                    "FROM budget_reservations WHERE id = :id"
                ),
                {"id": reservation_id},
            )
            status, charged, *used, reason, closed = found.one()
            return Row(status, charged, tuple(used), reason, closed)

    async def amounts(
        self, periods: PeriodIds | None = None
    ) -> list[tuple[Decimal, Decimal]]:
        """(reserved, spent) of the month, the day and the account."""
        async with self.factory() as session:
            found = await session.execute(
                text(
                    "SELECT reserved_usd, spent_usd FROM budget_periods "
                    "WHERE id = ANY (CAST(:ids AS bigint[])) "
                    "ORDER BY array_position(CAST(:ids AS bigint[]), id)"
                ),
                {"ids": list(periods or self.periods)},
            )
            return [(row.reserved_usd, row.spent_usd) for row in found]

    async def stop(self) -> str | None:
        """The reason of the emergency stop. None: it is off."""
        async with self.factory() as session:
            found = await session.execute(
                text(
                    "SELECT ai_emergency_stop, ai_emergency_stop_reason "
                    "FROM app_settings"
                )
            )
            on, reason = found.one()
            assert on is (reason is not None)
            return None if reason is None else str(reason)

    async def press_stop(self) -> None:
        async with self.factory() as session, session.begin():
            await session.execute(
                text(
                    "UPDATE app_settings SET ai_emergency_stop = true, "
                    "ai_emergency_stop_reason = 'by hand'"
                )
            )


@pytest.fixture
async def books(committing_sessions: SessionFactory) -> Books:
    async with committing_sessions() as session, session.begin():
        price = await insert_price(session)
        periods = await insert_periods(session)
    return Books(
        committing_sessions,
        BudgetSettler(committing_sessions, unsaved=UnsavedAnswers()),
        price,
        periods,
    )


def _proof(reservation_id: int) -> NoContactProof:
    error = httpcore.ConnectError()
    error.__cause__ = ConnectionRefusedError()
    proof = prove_no_contact(error, reservation_id)
    assert proof is not None
    return proof


def _events(logs: list[Any], name: str) -> list[dict[str, Any]]:
    return [dict(line) for line in logs if line["event"] == name]


# --- Each way to close ---------------------------------------------------------------


async def test_the_real_cost_is_spent_and_the_rest_is_free_again(books: Books) -> None:
    other = await books.add("reserved")
    made = await books.add()
    assert await books.amounts() == [(2 * WORST_CASE, _NONE)] * 3

    assert await books.settler.settle(made, USAGE) is Closed.SETTLED

    assert await books.row(made) == ("settled", COST, (1_000, 0, 0, 250), None, True)
    # What the other one set aside stays.
    assert await books.amounts() == [(WORST_CASE, COST)] * 3
    assert (await books.row(other)).status == "reserved"
    assert await books.stop() is None


async def test_every_kind_of_token_is_recorded_and_paid(books: Books) -> None:
    made = await books.add()

    result = await books.settler.settle(made, _usage(200, 300, 500, 100))

    assert result is Closed.SETTLED
    # 200 * 2 + 300 * 1 + 500 * 3 + 100 * 8 = 3,000 millionths.
    row = await books.row(made)
    assert (row.charged, row.used) == (D("0.003"), (1_000, 300, 500, 100))


async def test_using_exactly_what_was_reserved_is_no_overrun(books: Books) -> None:
    made = await books.add()

    # The worst case itself: all input written to the cache, all output used.
    result = await books.settler.settle(made, _usage(0, 0, 1_000, 1_000))

    assert result is Closed.SETTLED
    assert await books.amounts() == [(_NONE, WORST_CASE)] * 3
    assert await books.stop() is None


async def test_the_price_of_the_reservation_counts_not_the_one_of_today(
    books: Books,
) -> None:
    made = await books.add()
    async with books.factory() as session, session.begin():
        await insert_price(session, input=D("0.5"), output=D("0.5"), max_input=10)

    assert await books.settler.settle(made, USAGE) is Closed.SETTLED

    assert (await books.row(made)).charged == COST


async def test_an_unknown_cost_is_the_whole_reservation(books: Books) -> None:
    made = await books.add()

    assert await books.settler.charge_in_full(made) is Closed.SETTLED_UNKNOWN

    assert await books.row(made) == (
        "settled_unknown",
        WORST_CASE,
        (None,) * 4,
        None,
        True,
    )
    assert await books.amounts() == [(_NONE, WORST_CASE)] * 3
    # Happens every day. No reason to stop.
    assert await books.stop() is None


async def test_unusable_usage_is_charged_in_full_and_stops_everything(
    books: Books,
) -> None:
    made = await books.add()

    with capture_logs() as logs:
        result = await books.settler.charge_unusable_usage(made)

    assert result is Closed.SETTLED_UNKNOWN
    row = await books.row(made)
    assert (row.status, row.charged) == ("settled_unknown", WORST_CASE)
    assert await books.amounts() == [(_NONE, WORST_CASE)] * 3
    assert await books.stop() == (
        f"reservation {made}: the reported usage cannot be true"
    )
    assert _events(logs, "budget_usage_unusable") == [
        {
            "event": "budget_usage_unusable",
            "log_level": "error",
            "reservation_id": made,
        }
    ]


async def test_with_a_proof_nothing_is_charged(books: Books) -> None:
    made = await books.add()

    result = await books.settler.not_charged(made, _proof(made))

    assert result is Closed.NOT_CHARGED
    assert await books.row(made) == (
        "not_charged",
        _NONE,
        (None,) * 4,
        "never_connected",
        True,
    )
    assert await books.amounts() == [(_NONE, _NONE)] * 3


async def test_without_a_real_proof_nothing_happens(books: Books) -> None:
    made = await books.add()

    class Lookalike:
        reservation_id = made
        reason = "never_connected"

    class Inherited(NoContactProof):
        def __post_init__(self, seal: object) -> None:
            pass

    fakes: list[Any] = [
        None,
        True,
        ConnectionRefusedError(),
        Lookalike(),
        Inherited(made, "never_connected", None),
    ]
    for fake in fakes:
        with pytest.raises(TypeError, match="NoContactProof is required"):
            await books.settler.not_charged(made, fake)

    assert (await books.row(made)).status == "dispatched"


async def test_a_proof_is_for_one_reservation_only(books: Books) -> None:
    first, second = await books.add(), await books.add()

    with pytest.raises(ValueError, match="for another reservation"):
        await books.settler.not_charged(second, _proof(first))

    assert (await books.row(second)).status == "dispatched"
    assert await books.amounts() == [(2 * WORST_CASE, _NONE)] * 3


async def test_what_was_never_sent_is_released(books: Books) -> None:
    made = await books.add("reserved")

    assert await books.settler.release(made) is Closed.RELEASED

    assert await books.row(made) == ("released", _NONE, (None,) * 4, None, True)
    assert await books.amounts() == [(_NONE, _NONE)] * 3


# --- Every state, every way ----------------------------------------------------------

Close = Callable[[BudgetSettler, int], Awaitable[Closed]]
# The usage ``set_state("settled")`` writes: the same answer again.
_SAME = _usage(100, 0, 0, 100)
WAYS: dict[str, tuple[Close, str, Closed]] = {
    "settle": (lambda s, i: s.settle(i, _SAME), "dispatched", Closed.SETTLED),
    "not_charged": (
        lambda s, i: s.not_charged(i, _proof(i)),
        "dispatched",
        Closed.NOT_CHARGED,
    ),
    "charge_in_full": (
        lambda s, i: s.charge_in_full(i),
        "dispatched",
        Closed.SETTLED_UNKNOWN,
    ),
    "charge_unusable_usage": (
        lambda s, i: s.charge_unusable_usage(i),
        "dispatched",
        Closed.SETTLED_UNKNOWN,
    ),
    "release": (lambda s, i: s.release(i), "reserved", Closed.RELEASED),
}


@pytest.mark.parametrize("status", WAY)
@pytest.mark.parametrize("way", WAYS)
async def test_every_state_and_every_way_to_close(
    books: Books, way: str, status: str
) -> None:
    close, needed, done = WAYS[way]
    made = await books.add(status)
    row, amounts = await books.row(made), await books.amounts()

    result = await close(books.settler, made)

    if status == needed:
        assert result is done
        assert await books.row(made) != row
        # A second time changes nothing.
        row, amounts = await books.row(made), await books.amounts()
        assert await close(books.settler, made) is Closed.ALREADY_CLOSED
    elif status in ("reserved", "dispatched"):
        assert result is Closed.NOT_POSSIBLE
    else:
        assert result is Closed.ALREADY_CLOSED
    assert await books.row(made) == row
    assert await books.amounts() == amounts


@pytest.mark.parametrize("way", WAYS)
async def test_an_unknown_reservation_is_refused(books: Books, way: str) -> None:
    made = await books.add()

    with capture_logs() as logs:
        assert await WAYS[way][0](books.settler, made + 1) is Closed.NOT_POSSIBLE

    assert _events(logs, "budget_close_not_possible")
    assert (await books.row(made)).status == "dispatched"
    # An ANSWER to a call nobody reserved money for: nothing can be trusted.
    answered = way in ("settle", "charge_unusable_usage")
    assert (await books.stop() is not None) is answered
    assert str(made + 1) in str(await books.stop()) or not answered


@pytest.mark.parametrize("way", WAYS)
async def test_an_emergency_stop_does_not_keep_calls_from_being_closed(
    books: Books, way: str
) -> None:
    close, status, done = WAYS[way]
    made = await books.add(status)
    await books.press_stop()

    assert await close(books.settler, made) is done
    # Usage that cannot be true is a stop of its own, which nobody has seen yet.
    new = f"reservation {made}: the reported usage cannot be true"
    assert await books.stop() == (new if way == "charge_unusable_usage" else "by hand")


# --- More than was reserved ----------------------------------------------------------


@pytest.mark.parametrize(
    ("usage", "cost"),
    [
        # Each kind of token alone, at less than was reserved. More money alone
        # is the next test.
        (_usage(0, 1_001, 0, 1), "0.001009"),
        (_usage(1, 0, 0, 1_001), "0.00801"),
        (TOO_MUCH, "0.018"),
    ],
    ids=["input_tokens", "output_tokens", "tokens_and_money"],
)
async def test_an_overrun_is_recorded_and_stops_everything(
    books: Books, usage: TokenUsage, cost: str
) -> None:
    made = await books.add()

    with capture_logs() as logs:
        result = await books.settler.settle(made, usage)

    assert result is Closed.SETTLED_ABOVE_RESERVATION
    row = await books.row(made)
    # The real cost, also when it is lower than the reservation.
    assert (row.status, row.charged) == ("settled", D(cost))
    assert await books.amounts() == [(_NONE, D(cost))] * 3
    assert await books.stop() == f"reservation {made} {_EXCEEDED}"
    assert _events(logs, "budget_reservation_exceeded") == [
        {
            "event": "budget_reservation_exceeded",
            "log_level": "error",
            "reservation_id": made,
            "input_tokens": 1_000,
            "used_input_tokens": usage.input_tokens,
            "max_output_tokens": 1_000,
            "used_output_tokens": usage.output_tokens,
            "reserved_usd": "0.01100000",
            "charged_usd": f"{D(cost):.8f}",
            "beyond_the_price": False,
        }
    ]


async def test_more_money_alone_is_an_overrun(books: Books) -> None:
    """With tokens within the reservation the cost cannot be above it: the
    database refuses a reservation below the worst case. So this one is
    written with the triggers off (``replica``, one transaction)."""
    async with books.factory() as session, session.begin():
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        made = await insert_reservation(
            session, books.price, books.periods, reserved=D("0.00399999")
        )
        await set_state(session, made, "dispatched")
        await book(session, books.periods)

    result = await books.settler.settle(made, USAGE)

    assert result is Closed.SETTLED_ABOVE_RESERVATION
    assert (await books.row(made)).charged == COST
    assert await books.stop() == f"reservation {made} {_EXCEEDED}"


async def test_the_real_cost_is_recorded_above_the_limit(
    committing_sessions: SessionFactory,
) -> None:
    async with committing_sessions() as session, session.begin():
        price = await insert_price(session)
        # Room for the reservation, not for what it did cost.
        periods = await insert_periods(session, limit=D("0.012"))
    settler = BudgetSettler(committing_sessions, unsaved=UnsavedAnswers())
    books = Books(committing_sessions, settler, price, periods)
    made = await books.add()

    assert await settler.settle(made, TOO_MUCH) is Closed.SETTLED_ABOVE_RESERVATION

    assert await books.amounts() == [(_NONE, TOO_MUCH_COST)] * 3


async def test_after_an_overrun_nothing_new_is_reserved_or_sent(books: Books) -> None:
    waiting = await books.add("reserved")
    await books.settler.settle(await books.add(), TOO_MUCH)

    with pytest.raises(IntegrityError, match="the emergency stop is on"):
        await books.add("reserved")
    with pytest.raises(IntegrityError, match="the emergency stop is on"):
        async with books.factory() as session, session.begin():
            await set_state(session, waiting, "dispatched")


async def _stopped_at(books: Books) -> datetime:
    async with books.factory() as session:
        found = await session.execute(
            text("SELECT ai_emergency_stopped_at FROM app_settings")
        )
        at = found.scalar_one()
        assert isinstance(at, datetime)
        return at


async def test_an_overrun_is_a_new_stop_also_if_one_is_on(books: Books) -> None:
    """A stop is lifted by the time that was shown. If the earlier one kept its time and
    reason, whoever lifts it would lift the overrun as well, without ever being told:
    AI would go on with a price or a count that is known to be wrong."""
    made, another = await books.add(), await books.add()
    await books.press_stop()
    times = [await _stopped_at(books)]

    for one in (made, another):
        result = await books.settler.settle(one, TOO_MUCH)
        assert result is Closed.SETTLED_ABOVE_RESERVATION
        assert await books.stop() == f"reservation {one} {_EXCEEDED}"
        times.append(await _stopped_at(books))

    assert times[0] < times[1] < times[2]


async def test_the_new_stop_is_later_than_any_earlier_one(books: Books) -> None:
    """Also if the clock was put back."""
    made = await books.add()
    async with books.factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE app_settings SET ai_emergency_stop = true, "
                "ai_emergency_stopped_at = now() + interval '1 day'"
            )
        )
    before = await _stopped_at(books)
    await books.settler.settle(made, TOO_MUCH)
    assert await _stopped_at(books) == before + timedelta(microseconds=1)


async def test_within_the_reservation_a_stop_stays_as_it_is(books: Books) -> None:
    made = await books.add()
    await books.press_stop()
    before = await _stopped_at(books)
    assert await books.settler.settle(made, USAGE) is Closed.SETTLED
    assert (await books.stop(), await _stopped_at(books)) == ("by hand", before)


@pytest.mark.parametrize(
    ("reserved", "charged"),
    [
        # The listed price gives 0.100009.
        (WORST_CASE, D("0.100009")),
        # The reservation is more than that, and the real price unknown.
        (D("0.5"), D("0.5")),
    ],
)
async def test_input_beyond_the_price_costs_at_least_the_reservation(
    books: Books, reserved: Decimal, charged: Decimal
) -> None:
    made = await books.add(reserved=reserved)

    with capture_logs() as logs:
        result = await books.settler.settle(made, TOO_LONG)

    assert result is Closed.SETTLED_ABOVE_RESERVATION
    row = await books.row(made)
    assert (row.charged, row.used) == (charged, (100_001, 100_001, 0, 1))
    assert await books.stop() == f"reservation {made} {_BEYOND}"
    (line,) = _events(logs, "budget_reservation_exceeded")
    assert line["beyond_the_price"] is True


async def test_input_up_to_the_limit_of_the_price_is_no_overrun(books: Books) -> None:
    made = await books.add(input_tokens=100_000, reserved=D("0.5"))

    result = await books.settler.settle(made, _usage(100_000, 0, 0, 1))

    assert result is Closed.SETTLED
    assert (await books.row(made)).charged == D("0.200008")
    assert await books.stop() is None


@pytest.mark.parametrize(
    ("charged", "accepted"), [("0.00399999", False), ("0.004", True)]
)
async def test_the_database_refuses_less_than_the_tokens_cost(
    books: Books, charged: str, accepted: bool
) -> None:
    """The last line of defence, without the code: USAGE costs 0.004."""
    made = await books.add()

    async def settle() -> None:
        async with books.factory() as session, session.begin():
            await session.execute(
                text(
                    "UPDATE budget_reservations SET status = 'settled', "
                    "closed_at = now(), charged_usd = :charged, "
                    "used_input_tokens = 1000, used_cached_input_tokens = 0, "
                    "used_cache_write_tokens = 0, used_output_tokens = 250 "
                    "WHERE id = :id"
                ),
                {"charged": D(charged), "id": made},
            )
            await book(session, books.periods)

    if accepted:
        await settle()
    else:
        with pytest.raises(IntegrityError, match="charged less than was used"):
            await settle()
    assert (await books.row(made)).status == ("settled" if accepted else "dispatched")


# --- The database fails --------------------------------------------------------------


async def _falsify(books: Books) -> None:
    """Make the books wrong, so the next COMMIT that touches them fails.

    Nothing the application can do gets there: the triggers are off for this
    one transaction (``replica``; the test user is a superuser).
    """
    async with books.factory() as session, session.begin():
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        await session.execute(
            text("UPDATE budget_periods SET reserved_usd = reserved_usd + 0.1")
        )


@pytest.mark.parametrize("way", [*WAYS, "overrun"])
async def test_a_commit_that_fails_leaves_everything_as_it_was(
    books: Books, way: str
) -> None:
    close = WAYS[way][0] if way in WAYS else lambda s, i: s.settle(i, TOO_MUCH)
    made = await books.add("reserved" if way == "release" else "dispatched")
    await _falsify(books)
    row, amounts = await books.row(made), await books.amounts()

    with (
        capture_logs() as logs,
        pytest.raises(IntegrityError, match="do not match the reservations"),
    ):
        await close(books.settler, made)

    assert await books.row(made) == row
    assert await books.amounts() == amounts
    # The stop belongs to the same transaction.
    assert await books.stop() is None
    # Nothing says that it was closed. What went wrong is known all the same.
    # An answer is also kept.
    known = {
        "settle": ["budget_answer_kept"],
        "overrun": ["budget_reservation_exceeded", "budget_answer_kept"],
        "charge_unusable_usage": ["budget_usage_unusable", "budget_answer_kept"],
    }
    assert [line["event"] for line in logs] == known.get(way, [])


# --- After the day or the month ------------------------------------------------------


@pytest.mark.parametrize("way", WAYS)
async def test_the_money_goes_back_to_the_periods_it_came_from(
    books: Books, way: str
) -> None:
    """A reservation of a month that is over.

    The database accepts new reservations for today only, so this one is
    written with the triggers off (``replica``, one transaction). Closing it
    runs with all of them on.
    """
    close, status, done = WAYS[way]
    async with books.factory() as session, session.begin():
        month = date(2020, 1, 1)
        old = PeriodIds(
            await insert_period(session, "global", "month", month),
            await insert_period(session, "global", "day", date(2020, 1, 31)),
            await insert_period(session, "account", "month", month, account=ACCOUNT),
        )
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        made = await insert_reservation(session, books.price, old)
        for step in WAY[status]:
            await set_state(session, made, step)
        await book(session, old)

    assert await close(books.settler, made) is done

    spent = {Closed.SETTLED: D("0.001"), Closed.SETTLED_UNKNOWN: WORST_CASE}
    assert await books.amounts(old) == [(_NONE, spent.get(done, _NONE))] * 3
    # Those of today have nothing to do with it.
    assert await books.amounts() == [(_NONE, _NONE)] * 3


# --- Answers that come too late ------------------------------------------------------


async def test_a_late_answer_within_the_charge_changes_nothing(books: Books) -> None:
    made = await books.add("settled_unknown")
    row, amounts = await books.row(made), await books.amounts()

    with capture_logs() as logs:
        assert await books.settler.settle(made, USAGE) is Closed.ALREADY_CLOSED

    assert (await books.row(made), await books.amounts()) == (row, amounts)
    assert await books.stop() is None
    (line,) = logs
    assert (line["event"], line["log_level"]) == ("budget_late_answer", "warning")
    assert (line["reservation_id"], line["status"]) == (made, "settled_unknown")
    # Both amounts.
    assert (line["charged_usd"], line["cost_usd"]) == ("0.01100000", "0.00400000")


@pytest.mark.parametrize(
    ("status", "usage"),
    [
        ("settled_unknown", TOO_MUCH),
        # Cheaper than the charge, but more tokens than were reserved.
        ("settled_unknown", _usage(0, 1_001, 0, 1)),
        # Settled with 0.001, and now it was 0.004.
        ("settled", USAGE),
        # However little: there should have been no answer.
        ("released", _usage(0, 1, 0, 0)),
        ("not_charged", _usage(0, 1, 0, 0)),
        ("reserved", _usage(0, 1, 0, 0)),
    ],
)
async def test_a_late_answer_that_is_not_covered_stops_everything(
    books: Books, status: str, usage: TokenUsage
) -> None:
    made = await books.add(status)
    row, amounts = await books.row(made), await books.amounts()

    with capture_logs() as logs:
        result = await books.settler.settle(made, usage)

    assert result is (
        Closed.NOT_POSSIBLE if status == "reserved" else Closed.ALREADY_CLOSED
    )
    assert (await books.row(made), await books.amounts()) == (row, amounts)
    assert await books.stop() == (
        f"reservation {made}: an answer came that its charge does not cover"
    )
    (line,) = _events(logs, "budget_late_answer_not_covered")
    assert line["log_level"] == "error"
    assert (line["reservation_id"], line["status"]) == (made, status)


async def test_a_late_answer_beyond_the_price_is_never_covered(books: Books) -> None:
    # 0.5 on record, 0.100009 by the listed price. But that is not the price.
    made = await books.add("settled_unknown", reserved=D("0.5"))

    assert await books.settler.settle(made, TOO_LONG) is Closed.ALREADY_CLOSED
    assert await books.stop() is not None


@pytest.mark.parametrize("status", ["reserved", "released", "settled_unknown"])
async def test_unusable_usage_that_comes_late_stops_as_well(
    books: Books, status: str
) -> None:
    made = await books.add(status)
    row = await books.row(made)

    await books.settler.charge_unusable_usage(made)

    assert await books.row(made) == row
    assert await books.stop() is not None


@pytest.mark.parametrize("way", ["late_answer", "late_unusable", "unusable", "unknown"])
async def test_what_is_wrong_with_the_money_is_a_new_stop_also_if_one_is_on(
    books: Books, way: str
) -> None:
    """For the same reason as an overrun: see above."""
    made = await books.add("dispatched" if way == "unusable" else "released")
    await books.press_stop()
    before = await _stopped_at(books)

    if way == "late_answer":
        await books.settler.settle(made, USAGE)
    elif way == "unknown":
        made += 1_000
        await books.settler.settle(made, USAGE)
    else:
        await books.settler.charge_unusable_usage(made)

    reason = await books.stop()
    assert reason is not None and f"reservation {made}" in reason
    assert await _stopped_at(books) > before


async def test_the_same_answer_twice_is_harmless(books: Books) -> None:
    """Also if it was an overrun and a person has lifted the stop since."""
    for usage in (USAGE, TOO_MUCH):
        made = await books.add()
        await books.settler.settle(made, usage)
        async with books.factory() as session, session.begin():
            await session.execute(
                text("UPDATE app_settings SET ai_emergency_stop = false")
            )

        with capture_logs() as logs:
            assert await books.settler.settle(made, usage) is Closed.ALREADY_CLOSED

        assert logs == []
        assert await books.stop() is None


async def test_a_second_answer_that_costs_less_changes_nothing(books: Books) -> None:
    made = await books.add("settled")
    row = await books.row(made)

    with capture_logs() as logs:
        result = await books.settler.settle(
            made, dataclasses.replace(_SAME, output_tokens=50)
        )

    assert result is Closed.ALREADY_CLOSED
    assert [line["event"] for line in logs] == ["budget_late_answer"]
    assert await books.row(made) == row
    assert await books.stop() is None


# --- At the same time ----------------------------------------------------------------


async def _until_waiting(factory: SessionFactory, count: int) -> None:
    """Returns when ``count`` transactions wait for a lock."""
    for _ in range(400):
        async with factory() as session:
            found = await session.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = "
                    "current_database() AND cardinality(pg_blocking_pids(pid)) > 0"
                )
            )
            if found.scalar_one() >= count:
                return
        await asyncio.sleep(0.02)
    raise AssertionError("nobody waited")


async def _together(
    books: Books, held: str, *calls: Coroutine[Any, Any, Closed]
) -> list[Closed]:
    """Start all calls while the locks of ``held`` are taken, and let them go
    when each of them waits."""
    async with books.factory() as session:
        await session.execute(text(held))
        tasks = [asyncio.create_task(call) for call in calls]
        await _until_waiting(books.factory, len(tasks))
        await session.rollback()
    return list(await asyncio.wait_for(asyncio.gather(*tasks), 20))


async def test_of_several_at_once_exactly_one_closes(books: Books) -> None:
    made = await books.add()

    results = await _together(
        books,
        "SELECT id FROM budget_reservations FOR UPDATE",
        books.settler.settle(made, USAGE),
        books.settler.settle(made, USAGE),
        books.settler.charge_in_full(made),
    )

    assert results.count(Closed.ALREADY_CLOSED) == 2
    # Once, whoever it was.
    charged = (await books.row(made)).charged
    assert charged in (COST, WORST_CASE)
    assert await books.amounts() == [(_NONE, charged)] * 3


async def test_two_calls_closed_at_once_are_both_counted(books: Books) -> None:
    first, second = await books.add(), await books.add()

    results = await _together(
        books,
        "SELECT id FROM budget_periods FOR UPDATE",
        books.settler.settle(first, USAGE),
        books.settler.charge_in_full(second),
    )

    assert results == [Closed.SETTLED, Closed.SETTLED_UNKNOWN]
    assert await books.amounts() == [(_NONE, COST + WORST_CASE)] * 3


@pytest.mark.parametrize(("usage", "cost"), [(USAGE, COST), (TOO_MUCH, TOO_MUCH_COST)])
async def test_a_reservation_made_meanwhile_is_kept(
    books: Books, usage: TokenUsage, cost: Decimal
) -> None:
    """The same order of locks as ``BudgetGate``: the periods, and with the
    INSERT the row of switches. The overrun wants that row as well, and must
    not hold it while it waits for the periods."""
    made = await books.add()

    async with books.factory() as reserving:
        for period in books.periods:
            await reserving.execute(
                text(
                    "UPDATE budget_periods SET reserved_usd = reserved_usd + :amount "
                    "WHERE id = :id"
                ),
                {"amount": WORST_CASE, "id": period},
            )
        task = asyncio.create_task(books.settler.settle(made, usage))
        await _until_waiting(books.factory, 1)
        new = await insert_reservation(reserving, books.price, books.periods)
        await reserving.commit()
    await asyncio.wait_for(task, 20)

    assert (await books.row(new)).status == "reserved"
    assert await books.amounts() == [(WORST_CASE, cost)] * 3
    assert (await books.stop() is None) is (usage is USAGE)


@pytest.mark.parametrize("way", ["overrun", "unusable", "late_answer"])
async def test_a_stop_is_not_lost_while_an_earlier_one_is_lifted(
    books: Books, way: str
) -> None:
    made = await books.add("released" if way == "late_answer" else "dispatched")
    await books.press_stop()

    async with books.factory() as lifting:
        await lifting.execute(text("UPDATE app_settings SET ai_emergency_stop = false"))
        if way == "unusable":
            call = books.settler.charge_unusable_usage(made)
        else:
            call = books.settler.settle(made, TOO_MUCH)
        task = asyncio.create_task(call)
        # For everybody else the earlier stop is still on. That must not be
        # taken for an answer.
        await _until_waiting(books.factory, 1)
        await lifting.commit()
    await asyncio.wait_for(task, 20)

    reason = await books.stop()
    assert reason is not None and reason.startswith(f"reservation {made}")


async def test_the_locks_are_taken_in_the_agreed_order(books: Books) -> None:
    """The reservation, the month, the day, the account, the switches. Whoever
    reserves takes the last four in the same order, so nobody waits in a
    circle."""
    made = await books.add()
    order = [
        ("budget_reservations", made),
        *(("budget_periods", period) for period in books.periods),
        ("app_settings", 1),
    ]

    def lock(table: str, how: str) -> Any:
        # Fixed names from the list above.
        return text(f"SELECT id FROM {table} WHERE id = :id {how}")  # noqa: S608

    for position, (table, row_id) in enumerate(order):
        async with books.factory() as holding:
            await holding.execute(lock(table, "FOR UPDATE"), {"id": row_id})
            # An overrun: it needs all five.
            task = asyncio.create_task(books.settler.settle(made, TOO_MUCH))
            await _until_waiting(books.factory, 1)
            free = []
            async with books.factory() as asking:
                for other, other_id in order:
                    found = await asking.execute(
                        lock(other, "FOR UPDATE SKIP LOCKED"), {"id": other_id}
                    )
                    free.append(found.scalar_one_or_none() is not None)
            # Taken up to the one it waits for, and nothing after it.
            assert free == [False] * (position + 1) + [True] * (4 - position)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert (await books.row(made)).status == "dispatched"


# --- The queries ---------------------------------------------------------------------


async def test_every_query_needs_a_system_context(books: Books) -> None:
    made = await books.add()
    fake: Any = object()
    async with books.factory() as session:
        locked = await rows.lock_reservation(session, SystemContext("test"), made)
        assert locked is not None
        calls: list[Coroutine[Any, Any, Any]] = [
            rows.lock_reservation(session, fake, made),
            rows.lock_next_overdue(
                session, fake, dispatched_grace=DISPATCHED_GRACE, after=None
            ),
            rows.price_of(session, fake, locked),
            rows.move_money(session, fake, locked, COST),
            rows.mark_closed(session, fake, locked, ReservationStatus.RELEASED, _NONE),
        ]
        for call in calls:
            with pytest.raises(TypeError, match="SystemContext"):
                await call
