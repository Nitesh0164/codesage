"""Prices: the one a call is calculated with, and entering a new one.

``usable_price`` is what the budget asks before every reservation. It
answers with a price or with an error, never with "zero" or "unknown":
without a price nobody can say what a call costs, so there is no call.

``PriceBook`` is for the person who enters the prices (``uv run poe
model-price``). A price can never be changed or removed afterwards, so what
is known to be wrong is refused before it is written.
"""

import re
from dataclasses import dataclass
from datetime import datetime

import structlog
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock, utc_now
from app.core.money import MAX_TOKENS, InvalidPriceError, TokenRates
from app.models import ModelPrice
from app.repositories.context import SystemContext
from app.repositories.model_prices import add_price, price_in_force, prices_for

log = structlog.get_logger(__name__)

PRICES = SystemContext("model_prices")

# What the column takes. Asked here too, for a clear answer.
_MODEL_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


class PriceUnavailableError(RuntimeError):
    """No price that could be used. No call may be made."""


class PriceRefusedError(ValueError):
    """This price cannot be added. The message says why, in plain words."""


async def usable_price(
    session: AsyncSession, model: str, *, now: datetime
) -> ModelPrice:
    """The price in force, checked. Raises ``PriceUnavailableError``."""
    price = await price_in_force(session, PRICES, model, now=now)
    if price is None:
        raise PriceUnavailableError("the model has no price in force")
    try:
        # The database refuses such a row. Checked again all the same: from
        # here on the numbers decide how much money may be spent.
        _ = price.rates
    except InvalidPriceError:
        raise PriceUnavailableError("the price in force is not usable") from None
    return price


@dataclass(frozen=True)
class NewPrice:
    model: str
    rates: TokenRates
    max_input_tokens: int
    # None: from the moment it is saved.
    effective_from: datetime | None = None

    def check(self, *, call_limit: int, now: datetime) -> None:
        """Raise ``PriceRefusedError`` for what must not be added.

        ``call_limit``: the most input one call may have, from the settings.
        A price that ends below it would leave the longest calls without one.
        """
        if _MODEL_NAME.fullmatch(self.model) is None:
            raise PriceRefusedError("LLM_MODEL is not a name a price can be stored for")
        if self.max_input_tokens > MAX_TOKENS:
            raise PriceRefusedError(f"more than {MAX_TOKENS} input tokens")
        if self.max_input_tokens < call_limit:
            raise PriceRefusedError(
                f"the price has to cover {call_limit} input tokens "
                "(LLM_MAX_INPUT_TOKENS_PER_CALL)"
            )
        if self.effective_from is not None and self.effective_from < now:
            raise PriceRefusedError("a price cannot start in the past")


@dataclass(frozen=True)
class PriceList:
    # None: there is none, or none that could be used.
    in_force: ModelPrice | None
    # Those that will count one day, the next one first.
    scheduled: tuple[ModelPrice, ...]


class PriceBook:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        self._clock = clock

    async def list(self, model: str) -> PriceList:
        now = self._clock()
        async with self._sessions() as session:
            in_force: ModelPrice | None
            try:
                in_force = await usable_price(session, model, now=now)
            except PriceUnavailableError:
                in_force = None
            every = await prices_for(session, PRICES, model)
        coming: dict[datetime, ModelPrice] = {}
        for price in every:
            if price.effective_from > now:
                # Newest first: of two with the same time only the first
                # one, the correction, will ever count.
                coming.setdefault(price.effective_from, price)
        return PriceList(
            in_force=in_force,
            scheduled=tuple(coming[moment] for moment in sorted(coming)),
        )

    async def add(self, new: NewPrice, *, call_limit: int) -> ModelPrice:
        new.check(call_limit=call_limit, now=self._clock())
        try:
            async with self._sessions() as session, session.begin():
                price = await add_price(
                    session,
                    PRICES,
                    model=new.model,
                    rates=new.rates,
                    max_input_tokens=new.max_input_tokens,
                    effective_from=new.effective_from,
                )
        except IntegrityError:
            # The database has the last word, and its own clock: a time that
            # was still to come a moment ago may have passed.
            raise PriceRefusedError(
                "the database refused it; does it start in the past?"
            ) from None
        log.info(
            "model_price_added",
            model=price.model,
            price_id=price.id,
            effective_from=price.effective_from.isoformat(),
        )
        return price
