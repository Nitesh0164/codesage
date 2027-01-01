"""Queries for ``model_prices``: what a model costs at a given moment.

``price_in_force`` answers with the same rule the database applies to every
new reservation (trigger ``budget_reservations_guard``). If the two ever
disagreed, the database would refuse the reservation.

Prices are only read and added. Changing one is impossible (trigger
``model_prices_append_only``), so there is no function for it.

Nothing here commits.
"""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.money import TokenRates
from app.models import ModelPrice
from app.repositories.context import SystemContext


def _newest_first(model: str) -> Select[ModelPrice]:
    # The id decides between two with the same time: the one entered last
    # counts. That is how a mistake in a future price is corrected.
    return (
        select(ModelPrice)
        .where(ModelPrice.model == model)
        .order_by(ModelPrice.effective_from.desc(), ModelPrice.id.desc())
    )


async def price_in_force(
    session: AsyncSession, ctx: SystemContext, model: str, *, now: datetime
) -> ModelPrice | None:
    """The price that counts at ``now``. None: no call can be made.

    Before a reservation ``now`` should be the database's own ``now()`` in this
    transaction: it checks the price by that clock.
    """
    _require(ctx)
    _require_time_zone(now)
    found = await session.execute(
        _newest_first(model).where(ModelPrice.effective_from <= now).limit(1)
    )
    return found.scalar_one_or_none()


async def prices_for(
    session: AsyncSession, ctx: SystemContext, model: str
) -> Sequence[ModelPrice]:
    """Every price the model ever had or will have, newest first."""
    _require(ctx)
    return (await session.execute(_newest_first(model))).scalars().all()


async def add_price(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    model: str,
    rates: TokenRates,
    max_input_tokens: int,
    effective_from: datetime | None = None,
) -> ModelPrice:
    """Add a price. Without ``effective_from`` it counts from now on.

    "Now" is the database's own clock then: ours may be a little behind, and
    the database refuses a price that starts in the past.
    """
    _require(ctx)
    price = ModelPrice(
        model=model,
        input_usd_per_mtok=rates.input_usd,
        cached_input_usd_per_mtok=rates.cached_input_usd,
        cache_write_usd_per_mtok=rates.cache_write_usd,
        output_usd_per_mtok=rates.output_usd,
        max_input_tokens=max_input_tokens,
    )
    if effective_from is not None:
        _require_time_zone(effective_from)
        price.effective_from = effective_from
    session.add(price)
    # Sends the INSERT, and fills in the id and the times.
    await session.flush()
    return price


def _require(ctx: object) -> None:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")


def _require_time_zone(moment: datetime) -> None:
    # The driver would read a time without a zone as local time, silently.
    if moment.utcoffset() is None:
        raise ValueError("a time needs its time zone")
