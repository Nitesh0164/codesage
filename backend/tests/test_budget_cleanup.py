"""What a crash leaves behind (``BudgetSettler.clean_up`` and its job).

With sessions that commit. Reservations that are overdue already are written
with the triggers off where the database would refuse them (``replica``, one
transaction): it lets nobody dispatch after the time is up. The clean-up runs
with all triggers on, so every COMMIT also checks that the books balance.
"""

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, NamedTuple

import pytest
from sqlalchemy import text
from structlog.testing import capture_logs

from app.core.money import TokenUsage
from app.jobs.budget import BUDGET_SETTLER, clean_up_reservations
from app.services import budget_settle
from app.services.budget import CleanUp, Closed, UnsavedAnswers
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

_NONE = Decimal(0)
_MINUTE = timedelta(minutes=1)
# Costs 0.004.
USAGE = TokenUsage(
    input_tokens=1_000, cached_input_tokens=0, cache_write_tokens=0, output_tokens=250
)


class Books(NamedTuple):
    factory: SessionFactory
    settler: BudgetSettler
    price: int
    periods: PeriodIds

    async def now(self) -> datetime:
        """By the clock the clean-up uses. The one of this machine may differ."""
        async with self.factory() as session:
            moment = await session.scalar(text("SELECT clock_timestamp()"))
        assert isinstance(moment, datetime)
        return moment

    async def overdue(
        self,
        status: str,
        since: timedelta | datetime,
        *,
        periods: PeriodIds | None = None,
    ) -> int:
        """Its time was up ``since``. Negative: it is not yet."""
        moment = since if isinstance(since, datetime) else await self.now() - since
        where = periods or self.periods
        async with self.factory() as session, session.begin():
            await session.execute(text("SET LOCAL session_replication_role = replica"))
            made = await insert_reservation(
                session,
                self.price,
                where,
                created_at=moment - timedelta(minutes=10),
                expires_at=moment,
            )
            if status != "reserved":
                await set_state(session, made, "dispatched")
            if status not in ("reserved", "dispatched"):
                await set_state(session, made, status)
            await book(session, where)
        return made

    async def statuses(self) -> dict[int, str]:
        async with self.factory() as session:
            found = await session.execute(
                text("SELECT id, status FROM budget_reservations")
            )
            return {row.id: row.status for row in found}

    async def amounts(self) -> list[tuple[Decimal, Decimal]]:
        """(reserved, spent) of the month, the day and the account."""
        async with self.factory() as session:
            found = await session.execute(
                text("SELECT reserved_usd, spent_usd FROM budget_periods ORDER BY id")
            )
            return [(row.reserved_usd, row.spent_usd) for row in found][:3]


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


# --- What is due ---------------------------------------------------------------------


async def test_what_was_never_sent_is_released_when_its_time_is_up(
    books: Books,
) -> None:
    due = await books.overdue("reserved", timedelta(seconds=10))
    waiting = await books.overdue("reserved", -_MINUTE)

    with capture_logs() as logs:
        assert await books.settler.clean_up() == CleanUp(1, 0, 0)

    assert await books.statuses() == {due: "released", waiting: "reserved"}
    assert await books.amounts() == [(WORST_CASE, _NONE)] * 3
    assert logs == [
        {
            "event": "budget_reservation_cleaned_up",
            "log_level": "warning",
            "reservation_id": due,
            "result": "released",
            "reserved_usd": "0.01100000",
        }
    ]


async def test_what_was_sent_is_charged_in_full_after_the_grace(books: Books) -> None:
    # The grace is five minutes: a call may still be under way.
    inside = await books.overdue("dispatched", timedelta(minutes=4, seconds=45))
    after = await books.overdue("dispatched", timedelta(minutes=5, seconds=15))

    assert await books.settler.clean_up() == CleanUp(0, 1, 0)

    assert await books.statuses() == {inside: "dispatched", after: "settled_unknown"}
    assert await books.amounts() == [(WORST_CASE, WORST_CASE)] * 3


async def test_what_is_closed_is_left_alone(books: Books) -> None:
    for status in ("settled", "settled_unknown", "not_charged"):
        await books.overdue(status, timedelta(days=1))
    before = await books.statuses()

    assert await books.settler.clean_up() == CleanUp(0, 0, 0)
    assert await books.statuses() == before


async def test_calls_still_under_way_do_not_hide_what_is_due(
    books: Books, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(budget_settle, "MAX_CLOSED_PER_RUN", 1)
    # Older than the one that is due, and more than one run looks at.
    for _ in range(3):
        await books.overdue("dispatched", 4 * _MINUTE)
    due = await books.overdue("reserved", _MINUTE)

    assert await books.settler.clean_up() == CleanUp(1, 0, 0)
    assert (await books.statuses())[due] == "released"


async def test_a_run_is_limited_and_the_next_one_goes_on(
    books: Books, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(budget_settle, "MAX_CLOSED_PER_RUN", 2)
    made = [
        await books.overdue("reserved", 3 * _MINUTE),
        await books.overdue("reserved", 2 * _MINUTE),
        # The oldest, though it was made last.
        await books.overdue("dispatched", 30 * _MINUTE),
    ]

    assert await books.settler.clean_up() == CleanUp(1, 1, 0)
    assert await books.statuses() == {
        made[0]: "released",
        made[1]: "reserved",
        made[2]: "settled_unknown",
    }
    assert await books.settler.clean_up() == CleanUp(1, 0, 0)
    assert await books.settler.clean_up() == CleanUp(0, 0, 0)
    assert await books.amounts() == [(_NONE, WORST_CASE)] * 3


async def test_an_emergency_stop_does_not_stop_the_clean_up(books: Books) -> None:
    await books.overdue("reserved", _MINUTE)
    await books.overdue("dispatched", 10 * _MINUTE)
    async with books.factory() as session, session.begin():
        await session.execute(text("UPDATE app_settings SET ai_emergency_stop = true"))

    assert await books.settler.clean_up() == CleanUp(1, 1, 0)


async def test_an_answer_after_the_clean_up_changes_nothing(books: Books) -> None:
    made = await books.overdue("dispatched", 10 * _MINUTE)
    await books.settler.clean_up()

    assert await books.settler.settle(made, USAGE) is Closed.ALREADY_CLOSED

    assert await books.statuses() == {made: "settled_unknown"}
    assert await books.amounts() == [(_NONE, WORST_CASE)] * 3


# --- One that cannot be closed -------------------------------------------------------


@pytest.mark.parametrize(
    "damage",
    [
        # Refused at once: the amount would fall below zero.
        "reserved_usd = 0",
        # Refused at COMMIT: the books do not balance.
        "reserved_usd = reserved_usd + 0.1",
    ],
)
async def test_one_that_cannot_be_closed_does_not_hold_up_the_others(
    books: Books, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    # Fewer than are damaged: they must not use up the run either.
    monkeypatch.setattr(budget_settle, "MAX_CLOSED_PER_RUN", 1)
    async with books.factory() as session, session.begin():
        month = await session.scalar(
            text("SELECT starts_on FROM budget_periods WHERE id = :id"),
            {"id": books.periods.account_month},
        )
        account = await insert_period(
            session, "account", "month", month, account=ACCOUNT + 1
        )
    # The same moment for all, so the id decides who comes next.
    moment = await books.now() - _MINUTE
    broken = [
        await books.overdue(
            "reserved", moment, periods=books.periods._replace(account_month=account)
        )
        for _ in range(3)
    ]
    good = await books.overdue("reserved", moment)
    async with books.factory() as session, session.begin():
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        await session.execute(
            # One of the two texts above.
            text(f"UPDATE budget_periods SET {damage} WHERE id = :id"),  # noqa: S608
            {"id": account},
        )

    with capture_logs() as logs:
        assert await books.settler.clean_up() == CleanUp(1, 0, 3)

    assert await books.statuses() == dict.fromkeys(broken, "reserved") | {
        good: "released"
    }
    assert logs[:3] == [
        {
            "event": "budget_clean_up_failed",
            "log_level": "error",
            "reservation_id": one,
            "error_type": "IntegrityError",
        }
        for one in broken
    ]
    # They are tried again, once per run.
    assert await books.settler.clean_up() == CleanUp(0, 0, 3)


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


async def test_one_that_is_being_closed_is_left_to_whoever_does_it(
    books: Books,
) -> None:
    made = await books.overdue("dispatched", 10 * _MINUTE)

    async with books.factory() as holding:
        await holding.execute(text("SELECT id FROM budget_periods FOR UPDATE"))
        # Has the reservation, and waits for the first period.
        task = asyncio.create_task(books.settler.settle(made, USAGE))
        await _until_waiting(books.factory, 1)
        # Does not wait: it would, for ever, without SKIP LOCKED.
        assert await asyncio.wait_for(books.settler.clean_up(), 10) == CleanUp(0, 0, 0)
        await holding.rollback()

    assert await asyncio.wait_for(task, 20) is Closed.SETTLED
    assert await books.amounts() == [(_NONE, Decimal("0.004"))] * 3


async def test_two_clean_ups_at_once_close_each_one_once(books: Books) -> None:
    for minutes in range(1, 4):
        await books.overdue("reserved", minutes * _MINUTE)
        await books.overdue("dispatched", (minutes + 5) * _MINUTE)

    async with books.factory() as holding:
        await holding.execute(text("SELECT id FROM budget_periods FOR UPDATE"))
        tasks = [asyncio.create_task(books.settler.clean_up()) for _ in range(2)]
        # Each has taken one, a different one, and waits for the month.
        await _until_waiting(books.factory, 2)
        await holding.rollback()
    first, second = await asyncio.wait_for(asyncio.gather(*tasks), 20)

    assert first.released + second.released == 3
    assert first.charged_in_full + second.charged_in_full == 3
    assert first.failed + second.failed == 0
    assert min(sum(vars(first).values()), sum(vars(second).values())) >= 1
    assert await books.amounts() == [(_NONE, 3 * WORST_CASE)] * 3


# --- The job -------------------------------------------------------------------------


async def test_the_job_says_what_was_done(books: Books) -> None:
    await books.overdue("reserved", _MINUTE)
    await books.overdue("dispatched", 10 * _MINUTE)

    report = await clean_up_reservations({BUDGET_SETTLER: books.settler})

    assert report == "released=1 charged_in_full=1 failed=0"


async def test_the_job_hides_the_text_of_an_error() -> None:
    def no_database() -> Any:
        raise ConnectionError("leak-marker")

    sessions: Any = no_database
    # Not swallowed by the clean-up itself: nothing was looked at.
    with pytest.raises(ConnectionError):
        await BudgetSettler(sessions, unsaved=UnsavedAnswers()).clean_up()

    with capture_logs() as logs:
        report = await clean_up_reservations(
            {BUDGET_SETTLER: BudgetSettler(sessions, unsaved=UnsavedAnswers())}
        )

    assert report == "error"
    assert logs == [
        {
            "event": "budget_clean_up_error",
            "log_level": "error",
            "error_type": "ConnectionError",
        }
    ]
