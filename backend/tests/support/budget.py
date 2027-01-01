"""Rows of the budget tables, written with plain SQL.

Tests of the code that writes these tables, and of the rules the database
enforces, must not build their world with the code under test. The prices
and limits are made up for the tests.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, NamedTuple

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# What migrations 0011 and 0012 add, for tests that go back to an older one.
BUDGET_TABLES = frozenset(
    {
        "account_quotas",
        "app_settings",
        "budget_periods",
        "budget_reservations",
        "model_prices",
        "usage_ledger",
    }
)
# Triggers and functions together.
BUDGET_GUARDS = frozenset(
    {
        "app_settings_guard",
        "budget_books_balance",
        "budget_periods_books_balance",
        "budget_periods_guard",
        "budget_reservations_books_balance",
        "budget_reservations_charge",
        "budget_reservations_guard",
        "budget_reservations_overrun",
        "model_prices_append_only",
    }
)

TEST_MODEL = "test-model-1"
ACCOUNT = 7001
# For periods alone. A reservation needs those of today: `insert_periods`.
MONTH = date(2026, 12, 1)
DAY = date(2026, 12, 29)

# 1,000 tokens in and 1,000 out cost at most 1000 * (3 + 8) / 1,000,000.
PRICE: dict[str, Any] = {
    "model": TEST_MODEL,
    "input": Decimal("2"),
    "cached": Decimal("1"),
    # The highest input price, on purpose.
    "cache_write": Decimal("3"),
    "output": Decimal("8"),
    "max_input": 100_000,
}
WORST_CASE = Decimal("0.011")


class PeriodIds(NamedTuple):
    global_month: int
    global_day: int
    account_month: int


async def insert_price(session: AsyncSession, **changes: Any) -> int:
    """``effective_from`` is the database's now() unless given."""
    values = {**PRICE, "effective_from": None, **changes}
    row = await session.execute(
        text(
            "INSERT INTO model_prices (model, input_usd_per_mtok, "
            "cached_input_usd_per_mtok, cache_write_usd_per_mtok, "
            "output_usd_per_mtok, max_input_tokens, effective_from) VALUES "
            "(:model, :input, :cached, :cache_write, :output, :max_input, "
            "coalesce(CAST(:effective_from AS timestamptz), now())) RETURNING id"
        ),
        values,
    )
    return int(row.scalar_one())


async def insert_period(
    session: AsyncSession,
    scope: str,
    period: str,
    starts_on: date,
    *,
    account: int | None = None,
    limit: Decimal = Decimal("1"),
) -> int:
    row = await session.execute(
        text(
            "INSERT INTO budget_periods (scope, period, starts_on, "
            "github_account_id, limit_usd) VALUES (:scope, :period, :starts_on, "
            ":account, :limit) RETURNING id"
        ),
        {
            "scope": scope,
            "period": period,
            "starts_on": starts_on,
            "account": account,
            "limit": limit,
        },
    )
    return int(row.scalar_one())


async def insert_periods(
    session: AsyncSession, *, account: int = ACCOUNT, limit: Decimal = Decimal("1")
) -> PeriodIds:
    """The periods of today, by the database's clock."""
    found = await session.execute(text("SELECT (now() AT TIME ZONE 'UTC')::date"))
    today: date = found.scalar_one()
    month = today.replace(day=1)
    return PeriodIds(
        await insert_period(session, "global", "month", month, limit=limit),
        await insert_period(session, "global", "day", today, limit=limit),
        await insert_period(
            session, "account", "month", month, account=account, limit=limit
        ),
    )


async def insert_reservation(
    session: AsyncSession, price_id: int, periods: PeriodIds, **changes: Any
) -> int:
    """Does not touch ``reserved_usd`` of the periods: that is the caller's.

    A test that commits has to do it, or COMMIT is refused (``book``).
    """
    created_at = datetime.now(UTC)
    values = {
        "price": price_id,
        "month": periods.global_month,
        "day": periods.global_day,
        "account": periods.account_month,
        "input_tokens": 1_000,
        "max_output_tokens": 1_000,
        "reserved": WORST_CASE,
        "status": "reserved",
        "created_at": created_at,
        "expires_at": created_at + timedelta(minutes=10),
        "run": None,
        **changes,
    }
    row = await session.execute(
        text(
            "INSERT INTO budget_reservations (model_price_id, global_month_id, "
            "global_day_id, account_month_id, input_tokens, max_output_tokens, "
            "reserved_usd, status, created_at, expires_at, review_run_id) "
            "VALUES (:price, "
            ":month, :day, :account, :input_tokens, :max_output_tokens, "
            ":reserved, :status, :created_at, :expires_at, "
            "CAST(:run AS bigint)) RETURNING id"
        ),
        values,
    )
    return int(row.scalar_one())


async def set_state(session: AsyncSession, reservation_id: int, status: str) -> None:
    """Move a reservation on, with the columns that belong to the state."""
    assignments = {
        "dispatched": "dispatched_at = now()",
        "released": "closed_at = now(), charged_usd = 0",
        # 100 tokens in and 100 out cost 0.001 at PRICE.
        "settled": (
            "closed_at = now(), charged_usd = 0.001, used_input_tokens = 100, "
            "used_cached_input_tokens = 0, used_cache_write_tokens = 0, "
            "used_output_tokens = 100"
        ),
        "settled_unknown": "closed_at = now(), charged_usd = reserved_usd",
        "not_charged": (
            "closed_at = now(), charged_usd = 0, no_charge_reason = 'never_connected'"
        ),
    }[status]
    # Both parts come from the fixed table above.
    await session.execute(
        text(
            f"UPDATE budget_reservations SET status = :status, {assignments} "  # noqa: S608
            "WHERE id = :id"
        ),
        {"status": status, "id": reservation_id},
    )


async def book(session: AsyncSession, periods: PeriodIds) -> None:
    """Make the amounts of the periods match their reservations."""
    await session.execute(
        text(
            "UPDATE budget_periods b SET reserved_usd = (SELECT "
            "coalesce(sum(r.reserved_usd), 0) FROM budget_reservations r "
            "WHERE r.status IN ('reserved', 'dispatched') AND b.id IN "
            "(r.global_month_id, r.global_day_id, r.account_month_id)), "
            "spent_usd = (SELECT coalesce(sum(r.charged_usd), 0) "
            "FROM budget_reservations r WHERE b.id IN "
            "(r.global_month_id, r.global_day_id, r.account_month_id)) "
            "WHERE b.id = ANY (:ids)"
        ),
        {"ids": list(periods)},
    )
