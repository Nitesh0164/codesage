"""Queries that set money aside for a call and mark the call as sent.

Every change here is ONE conditional UPDATE: the question ("is there room?",
"was it sent before?") and the change are the same statement. PostgreSQL
locks the row for it and asks again if somebody else was changing it. Reading
first and writing afterwards would leave a gap in which two calls both see
the same free money.

Nothing here commits. The rules and the answers are in
``app.services.budget_reserve``.
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    BudgetPeriod,
    BudgetReservation,
    Installation,
    Repository,
    ReservationStatus,
)
from app.repositories.budgets import OpenPeriods
from app.repositories.context import SystemContext


async def database_now(session: AsyncSession, ctx: SystemContext) -> datetime:
    """The start of this transaction by the database's clock.

    The same moment for every ``now()`` of the transaction, also inside the
    triggers. So price, day and month are chosen by the clock they are
    checked with.
    """
    _require(ctx)
    return (await session.execute(select(func.now()))).scalar_one()


async def paying_account(
    session: AsyncSession, ctx: SystemContext, repository_id: int
) -> int | None:
    """GitHub's id of the account the repository belongs to right now.

    None if the repository is unknown or removed, or if its installation is
    suspended or gone.
    """
    _require(ctx)
    found = await session.execute(
        select(Installation.account_id)
        .join(Repository, Repository.installation_id == Installation.id)
        .where(
            Repository.id == repository_id,
            Repository.removed_at.is_(None),
            Installation.uninstalled_at.is_(None),
            Installation.suspended_at.is_(None),
        )
    )
    return found.scalar_one_or_none()


async def set_aside(
    session: AsyncSession, ctx: SystemContext, period_id: int, amount_usd: Decimal
) -> bool:
    """Promise the amount from one budget row. False: it does not fit.

    The row stays locked until the caller's transaction ends.
    """
    _require(ctx)
    fits = await session.execute(
        update(BudgetPeriod)
        .where(
            BudgetPeriod.id == period_id,
            BudgetPeriod.spent_usd + BudgetPeriod.reserved_usd + amount_usd
            <= BudgetPeriod.limit_usd,
        )
        # Relative: added to what is there now, not to what was once read.
        .values(reserved_usd=BudgetPeriod.reserved_usd + amount_usd)
        .returning(BudgetPeriod.id)
        .execution_options(synchronize_session=False)
    )
    return fits.scalar_one_or_none() is not None


async def add_reservation(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    review_run_id: int | None,
    model_price_id: int,
    periods: OpenPeriods,
    input_tokens: int,
    max_output_tokens: int,
    reserved_usd: Decimal,
    expires_at: datetime,
) -> int:
    """The record of the promise. The amount has to be in the three rows, or
    the database refuses the COMMIT."""
    _require(ctx)
    added = await session.execute(
        insert(BudgetReservation)
        .values(
            review_run_id=review_run_id,
            model_price_id=model_price_id,
            global_month_id=periods.global_month.id,
            global_day_id=periods.global_day.id,
            account_month_id=periods.account_month.id,
            input_tokens=input_tokens,
            max_output_tokens=max_output_tokens,
            reserved_usd=reserved_usd,
            expires_at=expires_at,
        )
        .returning(BudgetReservation.id)
    )
    return added.scalar_one()


async def mark_dispatched(
    session: AsyncSession, ctx: SystemContext, reservation_id: int
) -> bool:
    """False: there is no such reservation, or it is not waiting any more."""
    _require(ctx)
    moved = await session.execute(
        update(BudgetReservation)
        .where(
            BudgetReservation.id == reservation_id,
            BudgetReservation.status == ReservationStatus.RESERVED,
        )
        .values(status=ReservationStatus.DISPATCHED, dispatched_at=func.now())
        .returning(BudgetReservation.id)
        .execution_options(synchronize_session=False)
    )
    return moved.scalar_one_or_none() is not None


def _require(ctx: object) -> None:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
