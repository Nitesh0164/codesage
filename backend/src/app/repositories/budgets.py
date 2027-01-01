"""Queries for ``budget_periods`` and ``budget_reservations``.

Only what is needed before and around a reservation: the three budget rows
an AI call counts against, and reading reservations. Setting money aside,
sending and settling are not here.

Nothing here commits.
"""

from collections.abc import Sequence
from dataclasses import dataclass, fields
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import BindParameter, bindparam, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.money import limit_usd
from app.models import (
    BudgetPeriod,
    BudgetPeriodKind,
    BudgetReservation,
    BudgetScope,
    ReservationStatus,
)
from app.repositories.context import SystemContext

_ONE_OF_EACH = "uq_budget_periods_scope_period_starts_on_account"


@dataclass(frozen=True)
class BudgetLimits:
    """The limits a NEW period starts with. Rounded down on creation, so the
    database never rounds one up."""

    global_day: Decimal
    global_month: Decimal
    account_month: Decimal

    def __post_init__(self) -> None:
        for field in fields(self):
            rounded = limit_usd(getattr(self, field.name))
            # The way to set a field of a frozen dataclass while it is made.
            object.__setattr__(self, field.name, rounded)


@dataclass(frozen=True)
class OpenPeriods:
    """The three rows one call counts against, in the order they are locked."""

    global_month: BudgetPeriod
    global_day: BudgetPeriod
    account_month: BudgetPeriod


async def open_periods(
    session: AsyncSession,
    ctx: SystemContext,
    github_account_id: int,
    limits: BudgetLimits,
    *,
    now: datetime,
) -> OpenPeriods:
    """The budget rows of this moment. Missing ones are created.

    A row that exists keeps its limit: a changed setting counts from the next
    period on.

    A row created here blocks everybody who needs the same one until the
    caller commits. So the order is always the same (month, day, account),
    and two callers can wait for each other only one way round. That holds for
    one account per transaction: with two, their order would matter as well.

    ``now`` should be the database's own ``now()`` in this transaction. The
    database decides by its clock which day it is, and refuses a reservation
    for any other.
    """
    _require(ctx)
    _require_account(github_account_id)
    today = _utc(now).date()
    month = today.replace(day=1)
    return OpenPeriods(
        global_month=await _open(
            session,
            BudgetScope.GLOBAL,
            BudgetPeriodKind.MONTH,
            month,
            None,
            limits.global_month,
        ),
        global_day=await _open(
            session,
            BudgetScope.GLOBAL,
            BudgetPeriodKind.DAY,
            today,
            None,
            limits.global_day,
        ),
        account_month=await _open(
            session,
            BudgetScope.ACCOUNT,
            BudgetPeriodKind.MONTH,
            month,
            github_account_id,
            limits.account_month,
        ),
    )


async def _open(
    session: AsyncSession,
    scope: BudgetScope,
    period: BudgetPeriodKind,
    starts_on: date,
    github_account_id: int | None,
    limit: Decimal,
) -> BudgetPeriod:
    # Waits if somebody else is creating the same row, then does nothing.
    await session.execute(
        insert(BudgetPeriod)
        .values(
            scope=scope,
            period=period,
            starts_on=starts_on,
            github_account_id=github_account_id,
            limit_usd=limit,
        )
        .on_conflict_do_nothing(constraint=_ONE_OF_EACH)
    )
    found = await session.execute(
        select(BudgetPeriod)
        .where(
            BudgetPeriod.scope == scope,
            BudgetPeriod.period == period,
            BudgetPeriod.starts_on == starts_on,
            # `IS NOT DISTINCT FROM`: "= NULL" would find no global row.
            BudgetPeriod.github_account_id.is_not_distinct_from(github_account_id),
        )
        # The amounts as they are now, not as this session once read them.
        .execution_options(populate_existing=True)
    )
    return found.scalar_one()


async def reservation(
    session: AsyncSession, ctx: SystemContext, reservation_id: int
) -> BudgetReservation | None:
    _require(ctx)
    found = await session.execute(
        select(BudgetReservation)
        .where(BudgetReservation.id == reservation_id)
        .execution_options(populate_existing=True)
    )
    return found.scalar_one_or_none()


async def open_past_expiry(
    session: AsyncSession, ctx: SystemContext, *, now: datetime, limit: int
) -> Sequence[BudgetReservation]:
    """Reservations nobody is waiting for any more, oldest first.

    Only reads, and locks nothing: a row can be closed by somebody else right
    after. Whoever acts on one has to check its state again.
    """
    _require(ctx)
    moment = _utc(now)
    # Written into the statement instead of sent as parameters: only then can
    # PostgreSQL always tell that the partial index covers the question.
    still_open: BindParameter[list[str]] = bindparam(
        "still_open",
        [ReservationStatus.RESERVED.value, ReservationStatus.DISPATCHED.value],
        expanding=True,
        literal_execute=True,
    )
    found = await session.execute(
        select(BudgetReservation)
        .where(
            BudgetReservation.status.in_(still_open),
            BudgetReservation.expires_at <= moment,
        )
        .order_by(BudgetReservation.expires_at, BudgetReservation.id)
        .limit(limit)
        .execution_options(populate_existing=True)
    )
    return found.scalars().all()


def _utc(now: datetime) -> datetime:
    # Without an offset nobody knows which day it is.
    if now.utcoffset() is None:
        raise ValueError("a time with an offset is required")
    return now.astimezone(UTC)


def _require_account(github_account_id: object) -> None:
    # `type(...) is int`: True must not pass as account 1.
    if type(github_account_id) is not int or github_account_id <= 0:
        raise ValueError("not a GitHub account id")


def _require(ctx: object) -> None:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
