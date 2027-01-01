"""Money set aside for one call: what the database allows, and reading it.

The database is the last line of defence, so its rules are tested with plain
SQL. In the tests about states every statement is right except for the one
thing under test: only the rule in question can refuse it.
"""

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import product
from typing import Any, NamedTuple

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.money import TokenRates, worst_case_usd
from app.repositories import budgets
from app.repositories.context import SystemContext
from support.accounts import SessionFactory
from support.budget import (
    ACCOUNT,
    MONTH,
    WORST_CASE,
    PeriodIds,
    book,
    insert_period,
    insert_periods,
    insert_price,
    insert_reservation,
    set_state,
)
from support.database import downgrade_test_database, upgrade_test_database

TEST = SystemContext("budget_reservation_tests")
UNIT = Decimal("0.00000001")
NOVEMBER = date(2026, 11, 1)

_PRESS_STOP = "UPDATE app_settings SET ai_emergency_stop = true"
_STOPPED = "the emergency stop is on"
_NOT_TODAY = "not the periods of today"


class Budget(NamedTuple):
    price: int
    periods: PeriodIds


@pytest.fixture
def session(db_schema: None, db_session: AsyncSession) -> AsyncSession:
    return db_session


@pytest.fixture
async def budget(session: AsyncSession) -> Budget:
    return Budget(await insert_price(session), await insert_periods(session))


async def _reserve(session: AsyncSession, budget: Budget, **changes: Any) -> int:
    """In a savepoint: a refused statement leaves the transaction usable."""
    async with session.begin_nested():
        return await insert_reservation(
            session, changes.pop("price", budget.price), budget.periods, **changes
        )


async def _update(
    session: AsyncSession, reservation_id: int, assignments: str, **values: Any
) -> None:
    async with session.begin_nested():
        await session.execute(
            # The assignments are written in this file.
            text(f"UPDATE budget_reservations SET {assignments} WHERE id = :id"),  # noqa: S608
            {"id": reservation_id, **values},
        )


async def _row(session: AsyncSession, reservation_id: int) -> Any:
    found = await session.execute(
        text("SELECT * FROM budget_reservations WHERE id = :id"),
        {"id": reservation_id},
    )
    return found.one()


# --- States -------------------------------------------------------------------------

_WAY_TO: dict[str, tuple[str, ...]] = {
    "reserved": (),
    "dispatched": ("dispatched",),
    "released": ("released",),
    "settled": ("dispatched", "settled"),
    "settled_unknown": ("dispatched", "settled_unknown"),
    "not_charged": ("dispatched", "not_charged"),
}
_ALLOWED = {
    ("reserved", "dispatched"),
    ("reserved", "released"),
    ("dispatched", "settled"),
    ("dispatched", "settled_unknown"),
    ("dispatched", "not_charged"),
}
# Every column as the state wants it, wherever the row comes from.
_SENT = "dispatched_at = coalesce(dispatched_at, now())"
_CLOSED = "closed_at = coalesce(closed_at, now())"
# 100 tokens in and 100 out: 0.001 at the price of these tests.
_USED = (
    "used_input_tokens = 100, used_cached_input_tokens = 0, "
    "used_cache_write_tokens = 0, used_output_tokens = 100"
)
_UNUSED = (
    "used_input_tokens = NULL, used_cached_input_tokens = NULL, "
    "used_cache_write_tokens = NULL, used_output_tokens = NULL"
)
_REASON = "no_charge_reason = 'never_connected'"
_NO_REASON = "no_charge_reason = NULL"
_COLUMNS_OF = {
    "reserved": "dispatched_at = NULL, closed_at = NULL, charged_usd = NULL, "
    f"{_UNUSED}, {_NO_REASON}",
    "dispatched": f"{_SENT}, closed_at = NULL, charged_usd = NULL, "
    f"{_UNUSED}, {_NO_REASON}",
    "released": f"dispatched_at = NULL, {_CLOSED}, charged_usd = 0, "
    f"{_UNUSED}, {_NO_REASON}",
    "settled": f"{_SENT}, {_CLOSED}, charged_usd = 0.001, {_USED}, {_NO_REASON}",
    "settled_unknown": f"{_SENT}, {_CLOSED}, charged_usd = reserved_usd, "
    f"{_UNUSED}, {_NO_REASON}",
    "not_charged": f"{_SENT}, {_CLOSED}, charged_usd = 0, {_UNUSED}, {_REASON}",
}


async def _in_state(session: AsyncSession, budget: Budget, status: str) -> int:
    reservation_id = await _reserve(session, budget)
    for step in _WAY_TO[status]:
        await set_state(session, reservation_id, step)
    return reservation_id


@pytest.mark.parametrize(("old", "new"), list(product(_WAY_TO, _WAY_TO)))
async def test_a_state_only_moves_forward(
    session: AsyncSession, budget: Budget, old: str, new: str
) -> None:
    reservation_id = await _in_state(session, budget, old)
    move = f"status = '{new}', {_COLUMNS_OF[new]}"

    if (old, new) in _ALLOWED:
        await _update(session, reservation_id, move)
        assert (await _row(session, reservation_id)).status == new
        return
    before = await _row(session, reservation_id)
    with pytest.raises(IntegrityError, match=f"{old} cannot become {new}"):
        await _update(session, reservation_id, move)
    assert await _row(session, reservation_id) == before


@pytest.mark.parametrize("old", ["reserved", "dispatched"])
async def test_there_are_no_other_states(
    session: AsyncSession, budget: Budget, old: str
) -> None:
    reservation_id = await _in_state(session, budget, old)

    with pytest.raises(IntegrityError, match="cannot become"):
        await _update(session, reservation_id, "status = 'lost'")


@pytest.mark.parametrize(
    "status",
    ["dispatched", "released", "settled", "settled_unknown", "not_charged", "lost"],
)
async def test_a_reservation_starts_as_reserved(
    session: AsyncSession, budget: Budget, status: str
) -> None:
    with pytest.raises(IntegrityError, match="starts as reserved"):
        await _reserve(session, budget, status=status)


@pytest.mark.parametrize(
    ("column", "value"),
    [("dispatched_at", "now()"), ("closed_at", "now()"), ("charged_usd", "0")],
)
async def test_a_new_reservation_was_not_sent_closed_or_charged(
    session: AsyncSession, budget: Budget, column: str, value: str
) -> None:
    reservation_id = await _reserve(session, budget)
    same = (
        "model_price_id, global_month_id, global_day_id, account_month_id, "
        "input_tokens, max_output_tokens, reserved_usd, expires_at"
    )

    with pytest.raises(IntegrityError, match="status_matches_columns"):
        await session.execute(
            text(
                f"INSERT INTO budget_reservations ({same}, {column}) "  # noqa: S608
                f"SELECT {same}, {value} FROM budget_reservations WHERE id = :id"
            ),
            {"id": reservation_id},
        )


@pytest.mark.parametrize(
    ("new", "wrong"),
    [
        ("dispatched", "dispatched_at = NULL"),
        ("dispatched", "dispatched_at = now(), closed_at = now()"),
        ("dispatched", "dispatched_at = now(), charged_usd = 0.001"),
        ("released", "charged_usd = 0"),
        ("released", "closed_at = now()"),
        ("released", "closed_at = now(), charged_usd = 0.00000001"),
        ("released", "closed_at = now(), charged_usd = 0, dispatched_at = now()"),
        ("settled", f"charged_usd = 0.001, {_USED}"),
        ("settled_unknown", "charged_usd = reserved_usd"),
        ("settled_unknown", "closed_at = now()"),
        ("settled_unknown", "closed_at = now(), charged_usd = 0"),
        ("settled_unknown", "closed_at = now(), charged_usd = 0.01099999"),
        ("settled_unknown", "closed_at = now(), charged_usd = 0.01100001"),
        ("not_charged", f"charged_usd = 0, {_REASON}"),
        ("not_charged", f"closed_at = now(), {_REASON}"),
        ("not_charged", f"closed_at = now(), charged_usd = 0.00000001, {_REASON}"),
        ("not_charged", f"closed_at = now(), charged_usd = reserved_usd, {_REASON}"),
    ],
)
async def test_each_state_has_its_columns(
    session: AsyncSession, budget: Budget, new: str, wrong: str
) -> None:
    old = "reserved" if new in ("dispatched", "released") else "dispatched"
    reservation_id = await _in_state(session, budget, old)

    with pytest.raises(IntegrityError, match="status_matches_columns"):
        await _update(session, reservation_id, f"status = '{new}', {wrong}")


@pytest.mark.parametrize("charged", ["NULL", "0", "-0.001", "0.00099999"])
async def test_a_settled_call_costs_what_its_tokens_cost(
    session: AsyncSession, budget: Budget, charged: str
) -> None:
    reservation_id = await _in_state(session, budget, "dispatched")
    settle = f"status = 'settled', closed_at = now(), {_USED}, charged_usd ="

    with pytest.raises(IntegrityError, match="charged less than was used"):
        await _update(session, reservation_id, f"{settle} {charged}")
    await _update(session, reservation_id, f"{settle} 0.001")


@pytest.mark.parametrize(
    ("used", "refused_by"),
    [
        ({"input": "NULL"}, "charged less|usage_when_settled"),
        ({"cached_input": "NULL"}, "charged less|usage_when_settled"),
        ({"cache_write": "NULL"}, "charged less|usage_when_settled"),
        ({"output": "NULL"}, "charged less|usage_when_settled"),
        ({"input": "0", "output": "1"}, "usage_when_settled"),
        ({"cached_input": "-1"}, "usage_when_settled"),
        ({"cache_write": "-1"}, "usage_when_settled"),
        ({"output": "-1"}, "usage_when_settled"),
        ({"cached_input": "60", "cache_write": "41"}, "usage_when_settled"),
        ({"input": "10000001"}, "usage_when_settled"),
        ({"output": "10000001"}, "usage_when_settled"),
    ],
)
async def test_a_settled_call_names_its_tokens(
    session: AsyncSession, budget: Budget, used: dict[str, str], refused_by: str
) -> None:
    reservation_id = await _in_state(session, budget, "dispatched")
    tokens = {"input": "100", "cached_input": "0", "cache_write": "0", "output": "100"}
    columns = {
        "input": "used_input_tokens",
        "cached_input": "used_cached_input_tokens",
        "cache_write": "used_cache_write_tokens",
        "output": "used_output_tokens",
    }
    assignments = ", ".join(
        f"{columns[name]} = {value}" for name, value in (tokens | used).items()
    )

    # Enough for any of them: it is not the amount that is wrong.
    with pytest.raises(IntegrityError, match=refused_by):
        await _update(
            session,
            reservation_id,
            f"status = 'settled', closed_at = now(), charged_usd = 1000, {assignments}",
        )


@pytest.mark.parametrize("new", ["dispatched", "released", "settled_unknown"])
@pytest.mark.parametrize(
    ("extra", "refused_by"),
    [(_USED, "usage_when_settled"), (_REASON, "no_charge_needs_a_reason")],
)
async def test_only_the_right_state_has_usage_or_a_reason(
    session: AsyncSession, budget: Budget, new: str, extra: str, refused_by: str
) -> None:
    old = "dispatched" if new == "settled_unknown" else "reserved"
    reservation_id = await _in_state(session, budget, old)
    own = _COLUMNS_OF[new].replace(_UNUSED if extra == _USED else _NO_REASON, extra)

    with pytest.raises(IntegrityError, match=refused_by):
        await _update(session, reservation_id, f"status = '{new}', {own}")


@pytest.mark.parametrize("reason", ["NULL", "''", "'timeout'", "'http_429'"])
async def test_not_charged_needs_a_reason_that_is_proof(
    session: AsyncSession, budget: Budget, reason: str
) -> None:
    reservation_id = await _in_state(session, budget, "dispatched")

    with pytest.raises(IntegrityError, match="no_charge_needs_a_reason"):
        await _update(
            session,
            reservation_id,
            "status = 'not_charged', closed_at = now(), charged_usd = 0, "
            f"no_charge_reason = {reason}",
        )


@pytest.mark.parametrize("charged", ["NaN", "1000000.00000001"])
async def test_an_unusable_charge_is_refused(
    session: AsyncSession, budget: Budget, charged: str
) -> None:
    reservation_id = await _in_state(session, budget, "dispatched")

    with pytest.raises(IntegrityError, match="amounts_usable"):
        await _update(
            session,
            reservation_id,
            f"status = 'settled', closed_at = now(), {_USED}, "
            f"charged_usd = '{charged}'",
        )


async def test_a_call_may_cost_more_than_was_reserved(
    session: AsyncSession, budget: Budget
) -> None:
    reservation_id = await _in_state(session, budget, "dispatched")

    await _update(
        session,
        reservation_id,
        f"status = 'settled', closed_at = now(), charged_usd = 5, {_USED}",
    )

    row = await _row(session, reservation_id)
    assert (row.reserved_usd, row.charged_usd) == (WORST_CASE, 5)


async def test_an_overrun_stops_at_the_commit_and_not_before(
    session: AsyncSession, budget: Budget
) -> None:
    """The row of the switches has to be locked last. Locked in the middle, two
    transactions could wait for each other."""
    reservation_id = await _in_state(session, budget, "dispatched")
    stopped = text("SELECT ai_emergency_stop FROM app_settings")

    await _update(
        session,
        reservation_id,
        f"status = 'settled', closed_at = now(), charged_usd = 5, {_USED}",
    )
    assert await session.scalar(stopped) is False

    # What the COMMIT does. This test's transaction is rolled back instead.
    await session.execute(text("SET CONSTRAINTS budget_reservations_overrun IMMEDIATE"))
    assert await session.scalar(stopped) is True


@pytest.mark.parametrize("value", ["NULL", "dispatched_at + interval '1 second'"])
@pytest.mark.parametrize("new", ["settled", "settled_unknown", "not_charged"])
async def test_the_time_of_sending_is_final(
    session: AsyncSession, budget: Budget, new: str, value: str
) -> None:
    reservation_id = await _in_state(session, budget, "dispatched")

    with pytest.raises(IntegrityError, match="the time of sending is final"):
        await _update(
            session,
            reservation_id,
            f"status = '{new}', "
            + _COLUMNS_OF[new].replace(_SENT, f"dispatched_at = {value}"),
        )


@pytest.mark.parametrize(
    "change",
    [
        "id = DEFAULT",
        "review_run_id = 5",
        "model_price_id = :other_price",
        "global_month_id = :other_month",
        "global_day_id = :other_day",
        "account_month_id = :other_account",
        "input_tokens = input_tokens - 1",
        "max_output_tokens = max_output_tokens - 1",
        "reserved_usd = reserved_usd + 1",
        "created_at = created_at - interval '1 second'",
        "expires_at = expires_at + interval '1 second'",
    ],
)
async def test_only_the_state_changes(
    session: AsyncSession, budget: Budget, change: str
) -> None:
    reservation_id = await _reserve(session, budget)
    others = {
        "other_price": await insert_price(session),
        "other_month": await insert_period(session, "global", "month", NOVEMBER),
        "other_day": await insert_period(session, "global", "day", MONTH),
        "other_account": await insert_period(
            session, "account", "month", MONTH, account=ACCOUNT + 1
        ),
    }
    used = {name: value for name, value in others.items() if f":{name}" in change}

    # Together with a move that is allowed.
    with pytest.raises(IntegrityError, match="only the state changes"):
        await _update(
            session,
            reservation_id,
            f"status = 'dispatched', dispatched_at = now(), {change}",
            **used,
        )


@pytest.mark.parametrize("status", list(_WAY_TO))
async def test_a_reservation_is_never_deleted(
    session: AsyncSession, budget: Budget, status: str
) -> None:
    reservation_id = await _in_state(session, budget, status)

    with pytest.raises(IntegrityError, match="a reservation is never deleted"):
        async with session.begin_nested():
            await session.execute(text("DELETE FROM budget_reservations"))
    assert (await _row(session, reservation_id)).status == status


# --- The price ----------------------------------------------------------------------

_NOT_IN_FORCE = "not the price in force"


async def test_a_price_has_to_exist(session: AsyncSession, budget: Budget) -> None:
    with pytest.raises(IntegrityError, match=_NOT_IN_FORCE):
        await _reserve(session, budget, price=budget.price + 1000)


async def test_only_the_newest_price_counts(
    session: AsyncSession, budget: Budget
) -> None:
    # The same time (now() stands still here): the one entered last counts.
    newer = await insert_price(session)
    # Another model has a price of its own.
    await insert_price(session, model="test-model-2")

    with pytest.raises(IntegrityError, match=_NOT_IN_FORCE):
        await _reserve(session, budget)
    assert await _reserve(session, budget, price=newer)


async def test_a_future_price_does_not_count_yet(
    session: AsyncSession, budget: Budget
) -> None:
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    future = await insert_price(session, effective_from=tomorrow)

    with pytest.raises(IntegrityError, match=_NOT_IN_FORCE):
        await _reserve(session, budget, price=future)
    assert await _reserve(session, budget)


async def test_the_time_decides_before_the_order_of_entry(
    session: AsyncSession, budget: Budget
) -> None:
    # Prices in the past cannot be entered; here they are, for the test.
    await session.execute(text("ALTER TABLE model_prices DISABLE TRIGGER USER"))
    now = datetime.now(UTC)
    later = await insert_price(
        session, model="test-model-3", effective_from=now - timedelta(hours=1)
    )
    earlier = await insert_price(
        session, model="test-model-3", effective_from=now - timedelta(hours=2)
    )

    with pytest.raises(IntegrityError, match=_NOT_IN_FORCE):
        await _reserve(session, budget, price=earlier)
    assert await _reserve(session, budget, price=later)


async def test_a_reservation_keeps_its_price(
    session: AsyncSession, budget: Budget
) -> None:
    reservation_id = await _reserve(session, budget)
    await insert_price(session, input=Decimal("9"))

    await set_state(session, reservation_id, "dispatched")
    await set_state(session, reservation_id, "settled")

    row = await _row(session, reservation_id)
    assert (row.status, row.model_price_id) == ("settled", budget.price)


async def test_the_price_is_for_so_much_input_only(
    session: AsyncSession, budget: Budget
) -> None:
    with pytest.raises(IntegrityError, match="not for this much input"):
        await _reserve(session, budget, input_tokens=100_001, reserved=Decimal(1))
    assert await _reserve(session, budget, input_tokens=100_000, reserved=Decimal(1))


# --- The amount ---------------------------------------------------------------------

_TOO_LITTLE = "less than the worst case"


async def test_the_amount_covers_the_worst_case(
    session: AsyncSession, budget: Budget
) -> None:
    with pytest.raises(IntegrityError, match=_TOO_LITTLE):
        await _reserve(session, budget, reserved=WORST_CASE - UNIT)
    assert await _reserve(session, budget, reserved=WORST_CASE)


@pytest.mark.parametrize("highest", ["input", "cached", "cache_write"])
async def test_the_most_expensive_kind_of_input_counts(
    session: AsyncSession, budget: Budget, highest: str
) -> None:
    rates = {"input": Decimal(1), "cached": Decimal(1), "cache_write": Decimal(1)}
    price = await insert_price(
        session, model="test-model-4", **{**rates, highest: Decimal(5)}
    )

    # 1,000 tokens in at 5 and 1,000 out at 8 dollars per million.
    with pytest.raises(IntegrityError, match=_TOO_LITTLE):
        await _reserve(session, budget, price=price, reserved=Decimal("0.01299999"))
    assert await _reserve(session, budget, price=price, reserved=Decimal("0.013"))


@pytest.mark.parametrize(
    ("input_tokens", "output_tokens"), [(1, 1), (7, 13), (99_999, 3), (12_345, 6_789)]
)
async def test_the_code_and_the_database_agree_on_the_worst_case(
    session: AsyncSession, budget: Budget, input_tokens: int, output_tokens: int
) -> None:
    rates = TokenRates(
        input_usd=Decimal("0.123457"),
        cached_input_usd=Decimal("0.012347"),
        cache_write_usd=Decimal("0.154321"),
        output_usd=Decimal("0.987653"),
    )
    price = await insert_price(
        session,
        model="test-model-5",
        input=rates.input_usd,
        cached=rates.cached_input_usd,
        cache_write=rates.cache_write_usd,
        output=rates.output_usd,
    )
    call: dict[str, Any] = {
        "price": price,
        "input_tokens": input_tokens,
        "max_output_tokens": output_tokens,
    }
    amount = worst_case_usd(
        rates, input_tokens=input_tokens, output_tokens=output_tokens
    )

    with pytest.raises(IntegrityError, match=_TOO_LITTLE):
        await _reserve(session, budget, reserved=amount - UNIT, **call)
    assert await _reserve(session, budget, reserved=amount, **call)


@pytest.mark.parametrize("amount", ["NaN", "1000000.00000001"])
async def test_an_unusable_amount_is_refused(
    session: AsyncSession, budget: Budget, amount: str
) -> None:
    with pytest.raises(IntegrityError, match="amounts_usable"):
        await _reserve(session, budget, reserved=Decimal(amount))


@pytest.mark.parametrize(
    "changes",
    [
        {"input_tokens": 0},
        {"input_tokens": -1},
        {"max_output_tokens": 0},
        {"max_output_tokens": 10_000_001},
    ],
)
async def test_unusable_numbers_of_tokens_are_refused(
    session: AsyncSession, budget: Budget, changes: dict[str, int]
) -> None:
    with pytest.raises(IntegrityError, match="tokens_range"):
        await _reserve(session, budget, reserved=Decimal(100), **changes)


async def test_a_reservation_expires_after_it_was_made(
    session: AsyncSession, budget: Budget
) -> None:
    now = datetime.now(UTC)
    with pytest.raises(IntegrityError, match="expires_after_creation"):
        await _reserve(session, budget, created_at=now, expires_at=now)


async def test_a_reservation_expires_one_day(
    session: AsyncSession, budget: Budget
) -> None:
    await _reserve(session, budget)
    same = (
        "model_price_id, global_month_id, global_day_id, account_month_id, "
        "input_tokens, max_output_tokens, reserved_usd"
    )

    with pytest.raises(IntegrityError, match="expires_after_creation"):
        await session.execute(
            text(
                f"INSERT INTO budget_reservations ({same}, expires_at) "  # noqa: S608
                f"SELECT {same}, 'infinity' FROM budget_reservations"
            )
        )


async def test_what_has_expired_is_not_sent_any_more(
    session: AsyncSession, budget: Budget
) -> None:
    # Later than now(), which is when this transaction began, but over all the
    # same: a long transaction must not send with the time of its start.
    found = await session.execute(text("SELECT clock_timestamp()"))
    reservation_id = await _reserve(
        session,
        budget,
        created_at=datetime.now(UTC) - timedelta(hours=1),
        expires_at=found.scalar_one(),
    )

    with pytest.raises(IntegrityError, match="expired, cannot be sent any more"):
        await _update(
            session, reservation_id, "status = 'dispatched', dispatched_at = now()"
        )
    await set_state(session, reservation_id, "released")


# --- The periods --------------------------------------------------------------------


async def _today(session: AsyncSession) -> date:
    """By the database's clock, which is the one that counts."""
    found = await session.execute(text("SELECT (now() AT TIME ZONE 'UTC')::date"))
    today: date = found.scalar_one()
    return today


@pytest.mark.parametrize(
    ("column", "kind"),
    [
        ("month", "day"),
        ("month", "account"),
        ("day", "month"),
        ("day", "account"),
        ("account", "month"),
        ("account", "day"),
        ("month", "missing"),
        ("day", "missing"),
        ("account", "missing"),
    ],
)
async def test_each_period_is_of_its_kind(
    session: AsyncSession, budget: Budget, column: str, kind: str
) -> None:
    today = await _today(session)
    # The day that starts with the month: only its kind tells them apart.
    first_day = budget.periods.global_day
    if today.day != 1:
        first_day = await insert_period(session, "global", "day", today.replace(day=1))
    rows = {
        "month": budget.periods.global_month,
        "day": first_day,
        "account": budget.periods.account_month,
        "missing": 999_999,
    }

    with pytest.raises(IntegrityError, match=_NOT_TODAY):
        await _reserve(session, budget, **{column: rows[kind]})


@pytest.mark.parametrize("kind", ["month", "account"])
async def test_a_month_is_no_day_also_if_it_starts_today(
    session: AsyncSession, kind: str
) -> None:
    # Only possible without this check. Then the kind is all that differs.
    await session.execute(
        text(
            "ALTER TABLE budget_periods DROP CONSTRAINT "
            "ck_budget_periods_month_starts_on_the_first"
        )
    )
    budget = Budget(await insert_price(session), await insert_periods(session))
    today = await _today(session)
    if kind == "month":
        # On the 1st the global month of `budget` is that row.
        row = budget.periods.global_month
        if today.day != 1:
            row = await insert_period(session, "global", "month", today)
    else:
        row = await insert_period(
            session, "account", "month", today, account=ACCOUNT + 1
        )

    with pytest.raises(IntegrityError, match=_NOT_TODAY):
        await _reserve(session, budget, day=row)


@pytest.mark.parametrize("days", [-1, 1, -31])
async def test_the_day_is_today(
    session: AsyncSession, budget: Budget, days: int
) -> None:
    other = await _today(session) + timedelta(days=days)
    day = await insert_period(session, "global", "day", other)

    with pytest.raises(IntegrityError, match=_NOT_TODAY):
        await _reserve(session, budget, day=day)


@pytest.mark.parametrize("days", [-1, 31], ids=["last", "next"])
@pytest.mark.parametrize(
    "columns", [("month",), ("account",), ("month", "account")], ids="+".join
)
async def test_the_months_are_this_month(
    session: AsyncSession, budget: Budget, columns: tuple[str, ...], days: int
) -> None:
    first = (await _today(session)).replace(day=1)
    other = (first + timedelta(days=days)).replace(day=1)
    rows = {
        "month": await insert_period(session, "global", "month", other),
        "account": await insert_period(
            session, "account", "month", other, account=ACCOUNT
        ),
    }

    with pytest.raises(IntegrityError, match=_NOT_TODAY):
        await _reserve(session, budget, **{name: rows[name] for name in columns})


# At any moment it is another day than in UTC in at least one of the two.
@pytest.mark.parametrize("zone", ["Pacific/Kiritimati", "Etc/GMT+12"])
async def test_today_is_utc_whatever_the_connection_says(
    session: AsyncSession, budget: Budget, zone: str
) -> None:
    await session.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))

    assert await _reserve(session, budget)


# --- The books: what the periods say is what the reservations say ---------------------

_NO_MATCH = "the amounts do not match the reservations"


async def _check_the_books(session: AsyncSession) -> None:
    """What COMMIT does, in a transaction that is rolled back later."""
    async with session.begin_nested():
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        await session.execute(text("SET CONSTRAINTS ALL DEFERRED"))


async def _write(
    session: AsyncSession, period_id: int, *, reserved: Decimal, spent: Decimal
) -> None:
    await session.execute(
        text(
            "UPDATE budget_periods SET reserved_usd = :reserved, spent_usd = :spent "
            "WHERE id = :id"
        ),
        {"reserved": reserved, "spent": spent, "id": period_id},
    )


async def _count_in(session: AsyncSession, periods: PeriodIds) -> None:
    """One more worst case, in the order in which the rows are locked."""
    for period_id in periods:
        await session.execute(
            text(
                "UPDATE budget_periods SET reserved_usd = reserved_usd + :amount "
                "WHERE id = :id"
            ),
            {"amount": WORST_CASE, "id": period_id},
        )


async def _amounts(session: AsyncSession) -> list[tuple[Decimal, Decimal]]:
    rows = await session.execute(
        text("SELECT reserved_usd, spent_usd FROM budget_periods ORDER BY id")
    )
    return [(row[0], row[1]) for row in rows]


async def test_a_reservation_has_to_be_counted(
    session: AsyncSession, budget: Budget
) -> None:
    await _reserve(session, budget)

    with pytest.raises(IntegrityError, match=_NO_MATCH):
        await _check_the_books(session)
    await book(session, budget.periods)
    await _check_the_books(session)


@pytest.mark.parametrize("forgotten", [0, 1, 2], ids=PeriodIds._fields)
async def test_a_reservation_is_counted_in_all_three_periods(
    session: AsyncSession, budget: Budget, forgotten: int
) -> None:
    # The check for the new periods is done: from here on only the reservation
    # can be the reason to look at the forgotten one.
    await _check_the_books(session)
    await _reserve(session, budget)
    for number, period_id in enumerate(budget.periods):
        if number != forgotten:
            await _write(session, period_id, reserved=WORST_CASE, spent=Decimal(0))

    with pytest.raises(IntegrityError, match=_NO_MATCH):
        await _check_the_books(session)


@pytest.mark.parametrize("emptied", [0, 1, 2], ids=PeriodIds._fields)
@pytest.mark.parametrize("status", ["reserved", "dispatched"])
async def test_no_period_is_emptied_while_a_call_is_under_way(
    session: AsyncSession, budget: Budget, status: str, emptied: int
) -> None:
    await _in_state(session, budget, status)
    await book(session, budget.periods)
    # Done with the reservation: now only the period itself is looked at.
    await _check_the_books(session)

    await _write(
        session, budget.periods[emptied], reserved=Decimal(0), spent=Decimal(0)
    )

    with pytest.raises(IntegrityError, match=_NO_MATCH):
        await _check_the_books(session)


_CHARGE = Decimal("0.001")
_NOTHING = Decimal(0)
_AMOUNTS_OF = {
    "reserved": (WORST_CASE, _NOTHING),
    "dispatched": (WORST_CASE, _NOTHING),
    "released": (_NOTHING, _NOTHING),
    "settled": (_NOTHING, _CHARGE),
    "settled_unknown": (_NOTHING, WORST_CASE),
    "not_charged": (_NOTHING, _NOTHING),
}


@pytest.mark.parametrize("status", list(_WAY_TO))
async def test_each_state_has_its_amounts(
    session: AsyncSession, budget: Budget, status: str
) -> None:
    await _in_state(session, budget, status)
    right = _AMOUNTS_OF[status]
    # Also: charged, but still reserved.
    both = {(WORST_CASE, _CHARGE), (WORST_CASE, WORST_CASE)}

    for reserved, spent in (set(_AMOUNTS_OF.values()) | both) - {right}:
        with pytest.raises(IntegrityError, match=_NO_MATCH):
            async with session.begin_nested():
                for period_id in budget.periods:
                    await _write(session, period_id, reserved=reserved, spent=spent)
                await _check_the_books(session)

    for period_id in budget.periods:
        await _write(session, period_id, reserved=right[0], spent=right[1])
    await _check_the_books(session)


async def test_accounts_add_up_in_the_global_periods(
    session: AsyncSession, budget: Budget
) -> None:
    month = (await _today(session)).replace(day=1)
    second = await insert_period(
        session, "account", "month", month, account=ACCOUNT + 1
    )
    await _in_state(session, budget, "settled")
    await _reserve(session, budget)
    await _reserve(session, budget, account=second)
    expected = {
        budget.periods.global_month: 2 * WORST_CASE,
        budget.periods.global_day: 2 * WORST_CASE,
        budget.periods.account_month: WORST_CASE,
    }

    for period_id, reserved in expected.items():
        await _write(session, period_id, reserved=reserved, spent=_CHARGE)
    with pytest.raises(IntegrityError, match=_NO_MATCH):
        await _check_the_books(session)
    await _write(session, second, reserved=WORST_CASE, spent=_NOTHING)
    await _check_the_books(session)


@pytest.mark.parametrize("full", [0, 1, 2], ids=PeriodIds._fields)
async def test_settling_one_call_makes_no_room_above_the_limit_for_the_next(
    session: AsyncSession, budget: Budget, full: int
) -> None:
    first = await _in_state(session, budget, "dispatched")
    await book(session, budget.periods)
    await session.execute(
        text("UPDATE budget_periods SET limit_usd = :limit WHERE id = :id"),
        {"limit": 2 * WORST_CASE - UNIT, "id": budget.periods[full]},
    )
    await _check_the_books(session)

    await set_state(session, first, "settled_unknown")
    await _reserve(session, budget)
    # Both at once: what is reserved stays the same, so it does not grow.
    for period_id in budget.periods:
        await _write(session, period_id, reserved=WORST_CASE, spent=WORST_CASE)

    with pytest.raises(IntegrityError, match="reserved above the limit"):
        await _check_the_books(session)


# With sessions that really commit.


@pytest.mark.parametrize("status", ["dispatched", "settled", "released"])
async def test_a_call_moves_on_while_another_is_being_reserved(
    committing_sessions: SessionFactory, status: str
) -> None:
    async with committing_sessions() as session, session.begin():
        budget = Budget(await insert_price(session), await insert_periods(session))
        moving = await insert_reservation(session, budget.price, budget.periods)
        if status == "settled":
            await set_state(session, moving, "dispatched")
        await book(session, budget.periods)

    async def move() -> None:
        async with committing_sessions() as session, session.begin():
            if status != "dispatched":
                charge = _CHARGE if status == "settled" else _NOTHING
                for period_id in budget.periods:
                    await session.execute(
                        text(
                            "UPDATE budget_periods SET "
                            "spent_usd = spent_usd + :charge, "
                            "reserved_usd = reserved_usd - :amount WHERE id = :id"
                        ),
                        {"charge": charge, "amount": WORST_CASE, "id": period_id},
                    )
            await set_state(session, moving, status)

    async with committing_sessions() as first:
        await _count_in(first, budget.periods)
        await insert_reservation(first, budget.price, budget.periods)
        if status == "dispatched":
            # Changes no amount, so it waits for nobody.
            await move()
            await first.commit()
        else:
            task = asyncio.create_task(move())
            await _until_blocked_by(committing_sessions, await _pid(first))
            await first.commit()
            await task

    assert sorted(await _statuses(committing_sessions)) == sorted([status, "reserved"])


async def test_a_commit_without_counting_leaves_nothing(
    committing_sessions: SessionFactory,
) -> None:
    async with committing_sessions() as session, session.begin():
        budget = Budget(await insert_price(session), await insert_periods(session))

    async with committing_sessions() as session:
        await insert_reservation(session, budget.price, budget.periods)
        with pytest.raises(IntegrityError, match=_NO_MATCH):
            await session.commit()

    assert await _statuses(committing_sessions) == []


@pytest.mark.parametrize("counted_first", [True, False])
async def test_the_order_within_a_transaction_does_not_matter(
    committing_sessions: SessionFactory, counted_first: bool
) -> None:
    async with committing_sessions() as session, session.begin():
        budget = Budget(await insert_price(session), await insert_periods(session))

    async with committing_sessions() as session, session.begin():
        if counted_first:
            await _count_in(session, budget.periods)
        await insert_reservation(session, budget.price, budget.periods)
        if not counted_first:
            await _count_in(session, budget.periods)

    assert await _statuses(committing_sessions) == ["reserved"]


@pytest.mark.parametrize("counted_first", [True, False])
async def test_two_reservations_at_once_are_both_counted(
    committing_sessions: SessionFactory, counted_first: bool
) -> None:
    async with committing_sessions() as session, session.begin():
        budget = Budget(await insert_price(session), await insert_periods(session))

    async def reserve(session: AsyncSession) -> None:
        if counted_first:
            await _count_in(session, budget.periods)
        await insert_reservation(session, budget.price, budget.periods)
        if not counted_first:
            await _count_in(session, budget.periods)

    async def second() -> None:
        async with committing_sessions() as session, session.begin():
            await reserve(session)

    async with committing_sessions() as first:
        await reserve(first)
        task = asyncio.create_task(second())
        # It waits for the row of the global month.
        await _until_blocked_by(committing_sessions, await _pid(first))
        await first.commit()
    await asyncio.wait_for(task, 10)

    assert await _statuses(committing_sessions) == ["reserved", "reserved"]
    async with committing_sessions() as session:
        assert await _amounts(session) == [(2 * WORST_CASE, _NOTHING)] * 3


# --- The emergency stop -------------------------------------------------------------


async def test_the_stop_refuses_what_is_new_and_lets_the_rest_finish(
    session: AsyncSession, budget: Budget
) -> None:
    waiting = await _in_state(session, budget, "reserved")
    sent = await _in_state(session, budget, "dispatched")
    lost = await _in_state(session, budget, "dispatched")
    await session.execute(text(_PRESS_STOP))

    with pytest.raises(IntegrityError, match=_STOPPED):
        await _reserve(session, budget)
    with pytest.raises(IntegrityError, match=_STOPPED):
        await _update(session, waiting, "status = 'dispatched', dispatched_at = now()")

    await set_state(session, waiting, "released")
    await set_state(session, sent, "settled")
    await set_state(session, lost, "settled_unknown")


async def test_without_the_row_of_switches_nothing_is_reserved_or_sent(
    session: AsyncSession, budget: Budget
) -> None:
    waiting = await _in_state(session, budget, "reserved")
    # Only TRUNCATE gets past the trigger; no code of the app does that.
    await session.execute(text("TRUNCATE app_settings"))

    with pytest.raises(IntegrityError, match=_STOPPED):
        await _reserve(session, budget)
    with pytest.raises(IntegrityError, match=_STOPPED):
        await _update(session, waiting, "status = 'dispatched', dispatched_at = now()")
    await set_state(session, waiting, "released")


# With sessions that really commit.


async def _pid(session: AsyncSession) -> int:
    return int((await session.execute(text("SELECT pg_backend_pid()"))).scalar_one())


async def _until_blocked_by(factory: SessionFactory, pid: int) -> None:
    """Returns when a transaction waits for a lock ``pid`` holds."""
    for _ in range(400):
        async with factory() as session:
            found = await session.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE :pid = ANY(pg_blocking_pids(pid))"
                ),
                {"pid": pid},
            )
            if found.scalar_one():
                return
        await asyncio.sleep(0.02)
    raise AssertionError("nobody waited")


async def _committed(factory: SessionFactory) -> tuple[Budget, int]:
    async with factory() as session, session.begin():
        budget = Budget(await insert_price(session), await insert_periods(session))
        made = await insert_reservation(session, budget.price, budget.periods)
        await book(session, budget.periods)
        return budget, made


async def _statuses(factory: SessionFactory) -> list[str]:
    async with factory() as session:
        rows = await session.execute(
            text("SELECT status FROM budget_reservations ORDER BY id")
        )
        return list(rows.scalars())


@pytest.mark.parametrize("action", ["dispatch", "reserve"])
async def test_a_stop_under_way_wins(
    committing_sessions: SessionFactory, action: str
) -> None:
    budget, reservation_id = await _committed(committing_sessions)

    async def act() -> None:
        async with committing_sessions() as session, session.begin():
            if action == "dispatch":
                await set_state(session, reservation_id, "dispatched")
            else:
                await insert_reservation(session, budget.price, budget.periods)

    async with committing_sessions() as stopping:
        await stopping.execute(text(_PRESS_STOP))
        task = asyncio.create_task(act())
        await _until_blocked_by(committing_sessions, await _pid(stopping))
        await stopping.commit()

    with pytest.raises(IntegrityError, match=_STOPPED):
        await asyncio.wait_for(task, 10)
    assert await _statuses(committing_sessions) == ["reserved"]


async def test_a_stop_waits_for_a_dispatch_under_way(
    committing_sessions: SessionFactory,
) -> None:
    """When the stop is in, every request that left is on record."""
    _, reservation_id = await _committed(committing_sessions)

    async def stop() -> list[str]:
        async with committing_sessions() as session, session.begin():
            await session.execute(text(_PRESS_STOP))
        return await _statuses(committing_sessions)

    async with committing_sessions() as sending:
        await set_state(sending, reservation_id, "dispatched")
        task = asyncio.create_task(stop())
        await _until_blocked_by(committing_sessions, await _pid(sending))
        await sending.commit()

    assert await asyncio.wait_for(task, 10) == ["dispatched"]


# --- Reading ------------------------------------------------------------------------


async def test_a_reservation_is_read_as_it_is_now(
    session: AsyncSession, budget: Budget
) -> None:
    reservation_id = await _reserve(session, budget)
    first = await budgets.reservation(session, TEST, reservation_id)
    assert first is not None
    assert (first.id, first.status, first.reserved_usd, first.model_price_id) == (
        reservation_id,
        "reserved",
        WORST_CASE,
        budget.price,
    )

    await set_state(session, reservation_id, "dispatched")

    again = await budgets.reservation(session, TEST, reservation_id)
    assert again is not None and again.status == "dispatched"
    assert await budgets.reservation(session, TEST, reservation_id + 1) is None


async def test_open_reservations_past_their_time_oldest_first(
    session: AsyncSession, budget: Budget
) -> None:
    # Seen from an hour later: today all of them could still be sent.
    now = datetime.now(UTC) + timedelta(hours=1)

    async def expiring(seconds: int, *states: str) -> int:
        reservation_id = await _reserve(
            session,
            budget,
            expires_at=now + timedelta(seconds=seconds),
        )
        for status in states:
            await set_state(session, reservation_id, status)
        return reservation_id

    just_now = await expiring(0)
    oldest = await expiring(-60, "dispatched")
    middle = await expiring(-30)
    also_middle = await expiring(-30, "dispatched")
    await expiring(1)
    await expiring(1, "dispatched")
    await expiring(-90, "released")
    await expiring(-90, "dispatched", "settled")
    await expiring(-90, "dispatched", "settled_unknown")

    async def found(limit: int) -> list[int]:
        rows = await budgets.open_past_expiry(session, TEST, now=now, limit=limit)
        return [row.id for row in rows]

    assert await found(10) == [oldest, middle, also_middle, just_now]
    assert await found(2) == [oldest, middle]


async def test_looking_for_expired_ones_locks_nothing(
    committing_sessions: SessionFactory,
) -> None:
    _, reservation_id = await _committed(committing_sessions)
    later = datetime.now(UTC) + timedelta(days=1)

    async with committing_sessions() as reading, committing_sessions() as other:
        rows = await budgets.open_past_expiry(reading, TEST, now=later, limit=10)
        assert [row.id for row in rows] == [reservation_id]
        # NOWAIT: an error instead of waiting for a lock.
        await other.execute(text("SELECT 1 FROM budget_reservations FOR UPDATE NOWAIT"))


# --- The migration ------------------------------------------------------------------


async def _has_the_tables(factory: SessionFactory) -> bool:
    async with factory() as session:
        found = await session.execute(
            text("SELECT to_regclass('budget_reservations') IS NOT NULL")
        )
        return bool(found.scalar_one())


@pytest.mark.parametrize("reason", ["reservation", "stop"])
async def test_the_way_down_is_closed_with_a_reservation_or_a_stop(
    db_engine: AsyncEngine, committing_sessions: SessionFactory, reason: str
) -> None:
    # 0012 comes first on the way down, and only reservations concern it.
    stays = "0012" if reason == "reservation" else "0011"
    if reason == "reservation":
        await _committed(committing_sessions)
    else:
        async with committing_sessions() as session, session.begin():
            await session.execute(text(_PRESS_STOP))

    try:
        with pytest.raises(DBAPIError, match=f"{stays} has to stay"):
            await downgrade_test_database(db_engine, "0010")
        assert await _has_the_tables(committing_sessions)
    finally:
        await upgrade_test_database(db_engine)


async def test_the_way_down_waits_for_a_reservation_under_way(
    db_engine: AsyncEngine, committing_sessions: SessionFactory
) -> None:
    """Asked too early, the answer would be "none", and it would be dropped."""
    async with committing_sessions() as session, session.begin():
        budget = Budget(await insert_price(session), await insert_periods(session))

    try:
        async with committing_sessions() as reserving:
            await insert_reservation(reserving, budget.price, budget.periods)
            await book(reserving, budget.periods)
            task = asyncio.create_task(downgrade_test_database(db_engine, "0010"))
            await _until_blocked_by(committing_sessions, await _pid(reserving))
            await reserving.commit()
        with pytest.raises(DBAPIError, match="0012 has to stay"):
            await asyncio.wait_for(task, 20)
        assert await _statuses(committing_sessions) == ["reserved"]
    finally:
        await upgrade_test_database(db_engine)


async def test_the_way_down_is_open_with_prices_and_periods_only(
    db_engine: AsyncEngine, committing_sessions: SessionFactory
) -> None:
    async with committing_sessions() as session, session.begin():
        await insert_price(session)
        await insert_periods(session)

    try:
        await downgrade_test_database(db_engine, "0010")
        assert not await _has_the_tables(committing_sessions)
    finally:
        await upgrade_test_database(db_engine)

    async with committing_sessions() as session:
        row = await session.execute(
            text("SELECT ai_enabled, ai_emergency_stop FROM app_settings")
        )
        assert tuple(row.one()) == (False, False)
