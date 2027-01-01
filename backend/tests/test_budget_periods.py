"""The budget rows of a day and a month, and what the database allows there.

The rules are tested with plain SQL: the trigger has to hold whatever the
code does.
"""

import asyncio
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.money import MAX_USD, InvalidAmountError
from app.repositories import budgets
from app.repositories.budgets import BudgetLimits, OpenPeriods
from app.repositories.context import SystemContext, UserContext
from support.accounts import SessionFactory
from support.budget import ACCOUNT, DAY, MONTH, insert_period, insert_periods

TEST = SystemContext("budget_period_tests")
LIMITS = BudgetLimits(
    global_day=Decimal("1"), global_month=Decimal("10"), account_month=Decimal("2")
)
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
UNIT = Decimal("0.00000001")


@pytest.fixture
def session(db_schema: None, db_session: AsyncSession) -> AsyncSession:
    return db_session


async def _open(
    session: AsyncSession,
    *,
    now: datetime = NOW,
    limits: BudgetLimits = LIMITS,
    account: int = ACCOUNT,
) -> OpenPeriods:
    return await budgets.open_periods(session, TEST, account, limits, now=now)


def _ids(opened: OpenPeriods) -> tuple[int, int, int]:
    return opened.global_month.id, opened.global_day.id, opened.account_month.id


async def _count(session: AsyncSession) -> int:
    found = await session.execute(text("SELECT count(*) FROM budget_periods"))
    return int(found.scalar_one())


async def _update(
    session: AsyncSession, period_id: int, assignments: str, **values: Any
) -> None:
    """In a savepoint: a refused statement leaves the transaction usable."""
    async with session.begin_nested():
        await session.execute(
            # The assignments are written in this file.
            text(f"UPDATE budget_periods SET {assignments} WHERE id = :id"),  # noqa: S608
            {"id": period_id, **values},
        )


# --- Opening ----------------------------------------------------------------------


async def test_the_three_rows_are_created(session: AsyncSession) -> None:
    opened = await _open(session)

    rows = await session.execute(
        text(
            "SELECT id, scope, period, starts_on, github_account_id, limit_usd, "
            "spent_usd, reserved_usd FROM budget_periods ORDER BY id"
        )
    )
    month, day, account = _ids(opened)
    # Ordered by id: this is also the order in which they were created.
    assert [tuple(row) for row in rows] == [
        (month, "global", "month", MONTH, None, Decimal("10"), 0, 0),
        (day, "global", "day", DAY, None, Decimal("1"), 0, 0),
        (account, "account", "month", MONTH, ACCOUNT, Decimal("2"), 0, 0),
    ]


async def test_an_open_period_keeps_its_limit_and_is_read_fresh(
    session: AsyncSession,
) -> None:
    first = await _open(session)
    await session.execute(
        text("UPDATE budget_periods SET spent_usd = 0.25, reserved_usd = 0.5")
    )
    changed = BudgetLimits(Decimal("5"), Decimal("50"), Decimal("6"))

    second = await _open(session, limits=changed)

    assert _ids(second) == _ids(first)
    assert await _count(session) == 3
    for row, limit in (
        (second.global_month, 10),
        (second.global_day, 1),
        (second.account_month, 2),
    ):
        assert (row.limit_usd, row.spent_usd, row.reserved_usd) == (
            Decimal(limit),
            Decimal("0.25"),
            Decimal("0.5"),
        )
    # The next day starts with the changed limit; the month goes on.
    tomorrow = await _open(session, limits=changed, now=NOW + timedelta(days=1))
    assert tomorrow.global_day.limit_usd == 5
    assert tomorrow.global_month.limit_usd == 10


async def test_accounts_share_the_global_rows_only(session: AsyncSession) -> None:
    one = await _open(session)
    other = await _open(session, account=ACCOUNT + 1)

    assert _ids(one)[:2] == _ids(other)[:2]
    assert one.account_month.id != other.account_month.id
    assert other.account_month.github_account_id == ACCOUNT + 1


_INDIA = timezone(timedelta(hours=5, minutes=30))
_PACIFIC = timezone(timedelta(hours=-8))


@pytest.mark.parametrize(
    ("now", "day"),
    [
        (datetime(2026, 12, 29, 23, 59, 59, 999999, UTC), date(2026, 12, 29)),
        (datetime(2026, 12, 30, tzinfo=UTC), date(2026, 12, 30)),
        (datetime(2026, 11, 30, 23, 59, 59, 999999, UTC), date(2026, 11, 30)),
        (datetime(2026, 12, 1, tzinfo=UTC), date(2026, 12, 1)),
        (datetime(2026, 12, 31, 23, 59, 59, 999999, UTC), date(2026, 12, 31)),
        (datetime(2027, 1, 1, tzinfo=UTC), date(2027, 1, 1)),
        (datetime(2028, 2, 28, 23, 59, 59, 999999, UTC), date(2028, 2, 28)),
        (datetime(2028, 2, 29, tzinfo=UTC), date(2028, 2, 29)),
        (datetime(2028, 3, 1, tzinfo=UTC), date(2028, 3, 1)),
        (datetime(2027, 1, 1, 5, 29, 59, 999999, _INDIA), date(2026, 12, 31)),
        (datetime(2027, 1, 1, 5, 30, tzinfo=_INDIA), date(2027, 1, 1)),
        (datetime(2026, 12, 31, 15, 59, 59, tzinfo=_PACIFIC), date(2026, 12, 31)),
        (datetime(2026, 12, 31, 16, 0, tzinfo=_PACIFIC), date(2027, 1, 1)),
    ],
)
async def test_days_and_months_are_utc(
    session: AsyncSession, now: datetime, day: date
) -> None:
    opened = await _open(session, now=now)

    assert opened.global_day.starts_on == day
    month = date(day.year, day.month, 1)
    assert opened.global_month.starts_on == month
    assert opened.account_month.starts_on == month


async def test_a_new_month_is_a_new_budget(session: AsyncSession) -> None:
    last = await _open(session, now=datetime(2026, 12, 31, 23, 59, 59, 999999, UTC))
    first = await _open(session, now=datetime(2027, 1, 1, tzinfo=UTC))

    assert not set(_ids(last)) & set(_ids(first))


async def test_a_time_without_an_offset_is_refused() -> None:
    session: Any = None
    naive = datetime(2026, 12, 29, 12, 0)
    with pytest.raises(ValueError, match="offset"):
        await _open(session, now=naive)
    with pytest.raises(ValueError, match="offset"):
        await budgets.open_past_expiry(session, TEST, now=naive, limit=1)


@pytest.mark.parametrize("account", [0, -1, True, "7001", None, 1.0])
async def test_only_an_account_id_is_accepted(account: Any) -> None:
    session: Any = None
    with pytest.raises(ValueError, match="not a GitHub account id"):
        await _open(session, account=account)


def test_limits_are_rounded_down() -> None:
    limits = BudgetLimits(
        Decimal("0.999999999"), Decimal("1.000000019"), Decimal("2.5")
    )

    assert limits.global_day == Decimal("0.99999999")
    assert limits.global_month == Decimal("1.00000001")
    assert limits.account_month == Decimal("2.5")


@pytest.mark.parametrize("field", ["global_day", "global_month", "account_month"])
@pytest.mark.parametrize(
    "value", [Decimal(0), Decimal(-1), Decimal("NaN"), Decimal("1e-9"), 1.5, 1]
)
def test_an_unusable_limit_is_refused(field: str, value: Any) -> None:
    good = Decimal(1)
    values = {"global_day": good, "global_month": good, "account_month": good}
    with pytest.raises(InvalidAmountError):
        BudgetLimits(**{**values, field: value})


class _Pretender(SystemContext):
    pass


@pytest.mark.parametrize(
    "ctx",
    [None, "system", UserContext(1), _Pretender("x")],
    ids=["nothing", "text", "user", "subclass"],
)
async def test_only_the_system_handles_budgets(ctx: Any) -> None:
    session: Any = None
    with pytest.raises(TypeError, match="a SystemContext is required"):
        await budgets.open_periods(session, ctx, ACCOUNT, LIMITS, now=NOW)
    with pytest.raises(TypeError, match="a SystemContext is required"):
        await budgets.reservation(session, ctx, 1)
    with pytest.raises(TypeError, match="a SystemContext is required"):
        await budgets.open_past_expiry(session, ctx, now=NOW, limit=1)


# --- Two at the same moment: sessions that really commit ----------------------------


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


@pytest.mark.parametrize("first_commits", [True, False])
async def test_two_callers_at_once_end_with_one_row_each(
    committing_sessions: SessionFactory, first_commits: bool
) -> None:
    async def second() -> tuple[int, int, int]:
        async with committing_sessions() as session, session.begin():
            return _ids(await _open(session))

    async with committing_sessions() as session:
        first_ids = _ids(await _open(session))
        task = asyncio.create_task(second())
        await _until_blocked_by(committing_sessions, await _pid(session))
        if first_commits:
            await session.commit()
        else:
            await session.rollback()
    second_ids = await asyncio.wait_for(task, 10)

    assert (second_ids == first_ids) is first_commits
    async with committing_sessions() as session:
        assert await _count(session) == 3


async def test_many_callers_for_two_accounts_do_not_deadlock(
    committing_sessions: SessionFactory,
) -> None:
    async def one(account: int) -> tuple[int, int, int]:
        async with committing_sessions() as session, session.begin():
            return _ids(await _open(session, account=account))

    answers = await asyncio.wait_for(
        asyncio.gather(*[one(ACCOUNT + number % 2) for number in range(8)]), 20
    )

    assert len(set(answers)) == 2
    async with committing_sessions() as session:
        assert await _count(session) == 4


async def test_the_caller_commits(committing_sessions: SessionFactory) -> None:
    async with committing_sessions() as session:
        await _open(session)
        await session.rollback()
        assert await _count(session) == 0


# --- The database's own rules -------------------------------------------------------


@pytest.mark.parametrize(
    ("scope", "period", "account"),
    [
        ("global", "week", None),
        ("global", "month", ACCOUNT),
        ("global", "day", ACCOUNT),
        ("account", "month", None),
        ("account", "month", 0),
        ("account", "month", -1),
        ("account", "day", ACCOUNT),
        ("user", "month", ACCOUNT),
        ("user", "month", None),
    ],
)
async def test_other_kinds_of_periods_are_refused(
    session: AsyncSession, scope: str, period: str, account: int | None
) -> None:
    with pytest.raises(IntegrityError, match="scope_and_period_known"):
        await insert_period(session, scope, period, MONTH, account=account)


@pytest.mark.parametrize(
    ("scope", "period", "account"),
    [("global", "month", None), ("global", "day", None), ("account", "month", ACCOUNT)],
)
async def test_there_is_one_row_of_each(
    session: AsyncSession, scope: str, period: str, account: int | None
) -> None:
    await insert_period(session, scope, period, MONTH, account=account)

    with pytest.raises(IntegrityError, match="uq_budget_periods"):
        await insert_period(session, scope, period, MONTH, account=account)


@pytest.mark.parametrize(("scope", "account"), [("global", None), ("account", ACCOUNT)])
async def test_a_month_starts_on_the_first(
    session: AsyncSession, scope: str, account: int | None
) -> None:
    with pytest.raises(IntegrityError, match="month_starts_on_the_first"):
        await insert_period(session, scope, "month", date(2026, 12, 2), account=account)


@pytest.mark.parametrize("period", ["day", "month"])
@pytest.mark.parametrize("starts_on", ["infinity", "-infinity"])
async def test_a_period_starts_on_a_real_day(
    session: AsyncSession, period: str, starts_on: str
) -> None:
    with pytest.raises(IntegrityError, match="month_starts_on_the_first"):
        await session.execute(
            text(
                "INSERT INTO budget_periods (scope, period, starts_on, limit_usd) "
                "VALUES ('global', :period, CAST(CAST(:day AS text) AS date), 1)"
            ),
            {"period": period, "day": starts_on},
        )


@pytest.mark.parametrize("column", ["spent_usd", "reserved_usd"])
async def test_a_period_starts_at_zero(session: AsyncSession, column: str) -> None:
    with pytest.raises(IntegrityError, match="a period starts at zero"):
        await session.execute(
            text(
                f"INSERT INTO budget_periods (scope, period, starts_on, limit_usd, "  # noqa: S608
                f"{column}) VALUES ('global', 'day', '2026-12-29', 1, 0.00000001)"
            )
        )


@pytest.mark.parametrize("limit", ["0", "-1", "NaN", "1000000.00000001"])
async def test_an_unusable_limit_is_refused_by_the_database(
    session: AsyncSession, limit: str
) -> None:
    with pytest.raises(IntegrityError, match="amounts_usable"):
        await insert_period(session, "global", "day", DAY, limit=Decimal(limit))


async def test_the_highest_limit_is_allowed(session: AsyncSession) -> None:
    assert await insert_period(session, "global", "day", DAY, limit=MAX_USD)


@pytest.mark.parametrize(
    "change",
    [
        "id = DEFAULT",
        "scope = 'account'",
        "period = 'day'",
        "starts_on = '2026-11-01'",
        "github_account_id = 7002",
        "created_at = created_at - interval '1 day'",
    ],
)
async def test_only_the_amounts_change(session: AsyncSession, change: str) -> None:
    periods = await insert_periods(session)

    for period_id in (periods.global_month, periods.account_month):
        if change.startswith("scope") and period_id == periods.account_month:
            continue  # that would be no change
        with pytest.raises(IntegrityError, match="only the amounts change"):
            await _update(session, period_id, change)


@pytest.mark.parametrize("limit", ["1.00000001", "1000000", "NaN"])
async def test_a_limit_is_never_raised(session: AsyncSession, limit: str) -> None:
    day = await insert_period(session, "global", "day", DAY)

    with pytest.raises(IntegrityError, match="a limit can only be lowered"):
        await _update(session, day, f"limit_usd = '{limit}'")


async def test_a_limit_can_be_lowered_below_what_is_gone_already(
    session: AsyncSession,
) -> None:
    """How a person puts the brakes on in the middle of a period."""
    day = await insert_period(session, "global", "day", DAY)
    await _update(session, day, "spent_usd = 0.4, reserved_usd = 0.3")

    await _update(session, day, "limit_usd = 0.1")

    with pytest.raises(IntegrityError, match="above the limit"):
        await _update(session, day, "reserved_usd = reserved_usd + :unit", unit=UNIT)
    with pytest.raises(IntegrityError, match="a limit can only be lowered"):
        await _update(session, day, "limit_usd = 1")
    with pytest.raises(IntegrityError, match="amounts_usable"):
        await _update(session, day, "limit_usd = 0")
    # What is under way can still be settled.
    await _update(session, day, "spent_usd = 0.7, reserved_usd = 0")


async def test_what_was_spent_stays_spent(session: AsyncSession) -> None:
    day = await insert_period(session, "global", "day", DAY)
    await _update(session, day, "spent_usd = 0.5")

    with pytest.raises(IntegrityError, match="what was spent stays spent"):
        await _update(session, day, "spent_usd = :amount", amount=Decimal("0.5") - UNIT)
    await _update(session, day, "spent_usd = 0.5")


async def test_nothing_is_reserved_above_the_limit(session: AsyncSession) -> None:
    day = await insert_period(session, "global", "day", DAY)
    await _update(session, day, "spent_usd = 0.4, reserved_usd = 0.5")

    with pytest.raises(IntegrityError, match="above the limit"):
        await _update(
            session, day, "reserved_usd = :amount", amount=Decimal("0.6") + UNIT
        )
    # Exactly at the limit is within it.
    await _update(session, day, "reserved_usd = 0.6")
    # Now not even the smallest amount.
    with pytest.raises(IntegrityError, match="above the limit"):
        await _update(session, day, "reserved_usd = reserved_usd + :unit", unit=UNIT)


async def test_what_was_spent_may_pass_the_limit(session: AsyncSession) -> None:
    """A call did cost more than expected. That has to be written down, and
    then nothing more can be reserved."""
    day = await insert_period(session, "global", "day", DAY)
    await _update(session, day, "spent_usd = 0.4, reserved_usd = 0.6")

    await _update(session, day, "spent_usd = 1.5, reserved_usd = 0.2")

    with pytest.raises(IntegrityError, match="above the limit"):
        await _update(session, day, "reserved_usd = reserved_usd + :unit", unit=UNIT)
    await _update(session, day, "reserved_usd = 0")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("reserved_usd = -0.00000001", "amounts_usable"),
        ("spent_usd = 'NaN'", "amounts_usable"),
        ("spent_usd = 1000000.00000001", "amounts_usable"),
        # The trigger comes first; the check constraint would refuse it too.
        ("reserved_usd = 'NaN'", "above the limit"),
        ("spent_usd = -0.00000001", "what was spent stays spent"),
    ],
)
async def test_unusable_amounts_are_refused(
    session: AsyncSession, change: str, message: str
) -> None:
    day = await insert_period(session, "global", "day", DAY)

    with pytest.raises(IntegrityError, match=message):
        await _update(session, day, change)


@pytest.mark.parametrize("column", ["reserved_usd", "spent_usd"])
@pytest.mark.parametrize("value", ["NaN", "-1"])
async def test_the_amounts_are_checked_without_the_trigger_as_well(
    session: AsyncSession, column: str, value: str
) -> None:
    # Rolled back after the test, like everything else here.
    await session.execute(text("ALTER TABLE budget_periods DISABLE TRIGGER USER"))
    day = await insert_period(session, "global", "day", DAY)

    with pytest.raises(IntegrityError, match="amounts_usable"):
        await _update(session, day, f"{column} = '{value}'")


async def test_a_period_is_never_deleted(session: AsyncSession) -> None:
    await insert_periods(session)

    with pytest.raises(IntegrityError, match="a period is never deleted"):
        async with session.begin_nested():
            await session.execute(text("DELETE FROM budget_periods"))
    assert await _count(session) == 3
