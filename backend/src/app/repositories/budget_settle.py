"""Queries that close a reservation and move its money.

The order of the locks is the same for everybody who closes one: first the
reservation, then its periods (global month, global day, account month), and
the row of switches last. ``services/budget_settle.py`` keeps it by calling
the functions below in this order.

A reservation is returned as a copy, not as an object of the session: the
clean-up still needs it after a rollback, when such an object is empty.

Nothing here commits.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    BindParameter,
    DateTime,
    Row,
    Select,
    and_,
    bindparam,
    func,
    literal,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.money import TokenUsage
from app.models import (
    BudgetPeriod,
    BudgetReservation,
    ModelPrice,
    ReservationStatus,
)
from app.repositories.context import SystemContext

# The place of a reservation in the order of the clean-up.
Position = tuple[datetime, int]


@dataclass(frozen=True)
class Locked:
    """A reservation as it is while this transaction holds its lock."""

    id: int
    status: ReservationStatus
    model_price_id: int
    # In the order in which they are locked.
    period_ids: tuple[int, int, int]
    # What was set aside, in tokens and in money.
    input_tokens: int
    max_output_tokens: int
    reserved_usd: Decimal
    charged_usd: Decimal | None
    # None unless it is settled with a known cost.
    usage: TokenUsage | None
    expires_at: datetime

    @property
    def position(self) -> Position:
        return self.expires_at, self.id


async def lock_reservation(
    session: AsyncSession, ctx: SystemContext, reservation_id: int
) -> Locked | None:
    """Waits for whoever is busy with it, and returns what they left."""
    _require(ctx)
    found = await session.execute(
        _columns().where(BudgetReservation.id == reservation_id).with_for_update()
    )
    row = found.one_or_none()
    return None if row is None else _locked(row)


async def lock_next_overdue(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    dispatched_grace: timedelta,
    after: Position | None,
) -> Locked | None:
    """The next reservation nobody closed in time, by the database's clock.

    One that is locked is left out: somebody is closing it right now. If it
    changed since this statement began, PostgreSQL checks the conditions again
    with the new values once it has the lock.
    """
    _require(ctx)
    # Written into the statement instead of sent as parameters: only then can
    # PostgreSQL always tell that the partial index covers the question.
    still_open: BindParameter[list[str]] = bindparam(
        "still_open",
        [ReservationStatus.RESERVED.value, ReservationStatus.DISPATCHED.value],
        expanding=True,
        literal_execute=True,
    )
    query = _columns().where(
        BudgetReservation.status.in_(still_open),
        BudgetReservation.expires_at <= func.now(),
        # In the question, not sorted out afterwards: calls that are still
        # under way must not take the place of those that are due.
        or_(
            BudgetReservation.status == ReservationStatus.RESERVED,
            and_(
                BudgetReservation.status == ReservationStatus.DISPATCHED,
                BudgetReservation.expires_at <= func.now() - dispatched_grace,
            ),
        ),
    )
    if after is not None:
        expires_at, reservation_id = after
        query = query.where(
            tuple_(BudgetReservation.expires_at, BudgetReservation.id)
            > tuple_(
                literal(expires_at, DateTime(timezone=True)),
                literal(reservation_id, BigInteger),
            )
        )
    found = await session.execute(
        query.order_by(BudgetReservation.expires_at, BudgetReservation.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    row = found.one_or_none()
    return None if row is None else _locked(row)


async def price_of(
    session: AsyncSession, ctx: SystemContext, reservation: Locked
) -> ModelPrice:
    """The price it was calculated with, whatever is in force today."""
    _require(ctx)
    found = await session.execute(
        select(ModelPrice).where(ModelPrice.id == reservation.model_price_id)
    )
    # A foreign key, and prices are never deleted.
    return found.scalar_one()


async def move_money(
    session: AsyncSession, ctx: SystemContext, reservation: Locked, charged: Decimal
) -> None:
    """Take the reserved amount off its three periods, and add the charge.

    To the periods it came from, also when their day or month is over.
    Relative, so what others did to the same row in between is kept.
    """
    _require(ctx)
    # One statement each: a single one for all three would lock them in
    # whatever order PostgreSQL finds them.
    for period_id in reservation.period_ids:
        await session.execute(
            update(BudgetPeriod)
            .where(BudgetPeriod.id == period_id)
            .values(
                reserved_usd=BudgetPeriod.reserved_usd - reservation.reserved_usd,
                spent_usd=BudgetPeriod.spent_usd + charged,
            )
            .execution_options(synchronize_session=False)
        )


async def mark_closed(
    session: AsyncSession,
    ctx: SystemContext,
    reservation: Locked,
    status: ReservationStatus,
    charged: Decimal,
    *,
    usage: TokenUsage | None = None,
    no_charge_reason: str | None = None,
) -> None:
    """The database refuses a state that does not follow from the old one,
    and columns that do not belong to the new one."""
    _require(ctx)
    await session.execute(
        update(BudgetReservation)
        .where(BudgetReservation.id == reservation.id)
        .values(
            status=status,
            charged_usd=charged,
            # Not now(): that is when the transaction began, and it may have
            # waited for the lock.
            closed_at=func.clock_timestamp(),
            used_input_tokens=usage and usage.input_tokens,
            used_cached_input_tokens=usage and usage.cached_input_tokens,
            used_cache_write_tokens=usage and usage.cache_write_tokens,
            used_output_tokens=usage and usage.output_tokens,
            no_charge_reason=no_charge_reason,
        )
        .execution_options(synchronize_session=False)
    )


def _columns() -> Select[*tuple[object, ...]]:
    return select(
        BudgetReservation.id,
        BudgetReservation.status,
        BudgetReservation.model_price_id,
        BudgetReservation.global_month_id,
        BudgetReservation.global_day_id,
        BudgetReservation.account_month_id,
        BudgetReservation.input_tokens,
        BudgetReservation.max_output_tokens,
        BudgetReservation.reserved_usd,
        BudgetReservation.charged_usd,
        BudgetReservation.used_input_tokens,
        BudgetReservation.used_cached_input_tokens,
        BudgetReservation.used_cache_write_tokens,
        BudgetReservation.used_output_tokens,
        BudgetReservation.expires_at,
    )


def _locked(row: Row[*tuple[object, ...]]) -> Locked:
    usage = None
    if row.used_input_tokens is not None:
        usage = TokenUsage(
            input_tokens=row.used_input_tokens,
            cached_input_tokens=row.used_cached_input_tokens,
            cache_write_tokens=row.used_cache_write_tokens,
            output_tokens=row.used_output_tokens,
        )
    return Locked(
        id=row.id,
        status=ReservationStatus(row.status),
        model_price_id=row.model_price_id,
        period_ids=(row.global_month_id, row.global_day_id, row.account_month_id),
        input_tokens=row.input_tokens,
        max_output_tokens=row.max_output_tokens,
        reserved_usd=row.reserved_usd,
        charged_usd=row.charged_usd,
        usage=usage,
        expires_at=row.expires_at,
    )


def _require(ctx: object) -> None:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
