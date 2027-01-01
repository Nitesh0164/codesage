"""What a model costs, from when on. Append-only.

A person enters the prices (``uv run poe model-price``), after reading them
on OpenAI's page. No migration and no code contains one. **No row means no
price, and no price means no call.**

A row is never changed or deleted (trigger, migration ``0011``): every
reservation names the row it was calculated with, and that has to stay true.
A new price is a new row. A row counts from ``effective_from`` on, until one
with a later ``effective_from`` does. Of two with the same time, the one
entered last counts; that is how a mistake in a future price is corrected.
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.money import (
    MAX_PRICE_PER_MTOK,
    MAX_TOKENS,
    PRICE_DIGITS,
    PRICE_PLACES,
    TokenRates,
)
from app.models.base import Base

PRICE = Numeric(PRICE_DIGITS, PRICE_PLACES)
_PRICES = (
    "input_usd_per_mtok",
    "cached_input_usd_per_mtok",
    "cache_write_usd_per_mtok",
    "output_usd_per_mtok",
)


class ModelPrice(Base):
    __tablename__ = "model_prices"
    __table_args__ = (
        CheckConstraint("model ~ '^[a-z0-9][a-z0-9._-]*$'", name="model_is_a_name"),
        # The upper bound also refuses NaN, which PostgreSQL sorts above
        # every number.
        CheckConstraint(
            " AND ".join(
                f"{name} > 0 AND {name} <= {MAX_PRICE_PER_MTOK}" for name in _PRICES
            ),
            name="prices_usable",
        ),
        CheckConstraint(
            f"max_input_tokens BETWEEN 1 AND {MAX_TOKENS}",
            name="max_input_tokens_range",
        ),
        Index(
            "ix_model_prices_model_effective_from_id", "model", "effective_from", "id"
        ),
    )

    # The version of the price. Reservations point at it.
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    model: Mapped[str] = mapped_column(String(64))
    # US dollars per million tokens.
    input_usd_per_mtok: Mapped[Decimal] = mapped_column(PRICE)
    cached_input_usd_per_mtok: Mapped[Decimal] = mapped_column(PRICE)
    cache_write_usd_per_mtok: Mapped[Decimal] = mapped_column(PRICE)
    output_usd_per_mtok: Mapped[Decimal] = mapped_column(PRICE)
    # The price holds for calls with at most this much input. OpenAI charges
    # more per token for longer ones.
    max_input_tokens: Mapped[int] = mapped_column(Integer)
    effective_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )

    @property
    def rates(self) -> TokenRates:
        """Checked again: raises ``InvalidPriceError`` for an unusable row."""
        return TokenRates(
            input_usd=self.input_usd_per_mtok,
            cached_input_usd=self.cached_input_usd_per_mtok,
            cache_write_usd=self.cache_write_usd_per_mtok,
            output_usd=self.output_usd_per_mtok,
        )
