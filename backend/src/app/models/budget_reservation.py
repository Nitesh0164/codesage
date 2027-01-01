"""Money set aside for one AI call, before the call.

    reserved ----> released            never sent: costs nothing
        |
        v
    dispatched --> settled             sent, and the cost is known
        |
        +--------> settled_unknown     sent, and nobody knows: charged in full
        |
        +--------> not_charged         proof that nothing ever left: costs nothing

**``dispatched`` is committed BEFORE the request leaves.** So whatever a
crash leaves behind can be told apart: a row that is still ``reserved`` was
never sent and may be released, a ``dispatched`` one may have cost money and
can only be settled. There is no way back and no way around (triggers,
migrations ``0011`` and ``0012``). ``not_charged`` needs the proof of
``app.core.no_contact``; an error of the provider is none.

**A call that used more than was reserved**, in money or in tokens, is recorded
with its real cost, and the same transaction switches the emergency stop on
(trigger, migration ``0012``): the worst case was wrong, so no other call is
safe either.

``model_price_id`` is the exact version of the price the amount was
calculated with. The three period columns are the budget rows the amount was
taken from; it goes back to the same ones, also when a day or month ended in
between.

The database checks a new row itself: the price is the one in force, the
amount covers the worst case, the periods are those of today (by the
database's clock, UTC), and nobody pulled the emergency stop. The stop is
checked again at ``dispatched``, and a reservation past ``expires_at`` cannot
be sent any more. At COMMIT the amounts of the three periods have to match
the sums over their reservations.
"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.money import MAX_TOKENS, MAX_USD, USD_DIGITS, USD_PLACES
from app.models.base import Base

USD = Numeric(USD_DIGITS, USD_PLACES)


class ReservationStatus(StrEnum):
    RESERVED = "reserved"
    DISPATCHED = "dispatched"
    RELEASED = "released"
    SETTLED = "settled"
    SETTLED_UNKNOWN = "settled_unknown"
    NOT_CHARGED = "not_charged"


# What each state says about the three columns that are filled in later.
_STATES = (
    "(status = 'reserved' AND dispatched_at IS NULL"
    " AND closed_at IS NULL AND charged_usd IS NULL)"
    " OR (status = 'dispatched' AND dispatched_at IS NOT NULL"
    " AND closed_at IS NULL AND charged_usd IS NULL)"
    " OR (status = 'released' AND dispatched_at IS NULL"
    " AND closed_at IS NOT NULL AND charged_usd IS NOT NULL AND charged_usd = 0)"
    " OR (status = 'settled' AND dispatched_at IS NOT NULL"
    " AND closed_at IS NOT NULL AND charged_usd IS NOT NULL AND charged_usd > 0)"
    " OR (status = 'settled_unknown' AND dispatched_at IS NOT NULL"
    " AND closed_at IS NOT NULL AND charged_usd IS NOT NULL"
    " AND charged_usd = reserved_usd)"
    " OR (status = 'not_charged' AND dispatched_at IS NOT NULL"
    " AND closed_at IS NOT NULL AND charged_usd IS NOT NULL AND charged_usd = 0)"
)
# Reported by the provider, and there exactly when the cost is known.
_USAGE = (
    "(status = 'settled' AND used_input_tokens IS NOT NULL"
    " AND used_cached_input_tokens IS NOT NULL"
    " AND used_cache_write_tokens IS NOT NULL AND used_output_tokens IS NOT NULL"
    f" AND used_input_tokens BETWEEN 1 AND {MAX_TOKENS}"
    " AND used_cached_input_tokens >= 0 AND used_cache_write_tokens >= 0"
    " AND used_cached_input_tokens::bigint + used_cache_write_tokens"
    " <= used_input_tokens"
    f" AND used_output_tokens BETWEEN 0 AND {MAX_TOKENS})"
    " OR (status <> 'settled' AND used_input_tokens IS NULL"
    " AND used_cached_input_tokens IS NULL"
    " AND used_cache_write_tokens IS NULL AND used_output_tokens IS NULL)"
)


class BudgetReservation(Base):
    __tablename__ = "budget_reservations"
    __table_args__ = (
        CheckConstraint(_STATES, name="status_matches_columns"),
        CheckConstraint(_USAGE, name="usage_when_settled"),
        CheckConstraint(
            "(status = 'not_charged' AND no_charge_reason IS NOT NULL"
            " AND no_charge_reason = 'never_connected')"
            " OR (status <> 'not_charged' AND no_charge_reason IS NULL)",
            name="no_charge_needs_a_reason",
        ),
        CheckConstraint(
            f"reserved_usd > 0 AND reserved_usd <= {MAX_USD}"
            f" AND (charged_usd IS NULL OR charged_usd <= {MAX_USD})",
            name="amounts_usable",
        ),
        CheckConstraint(
            f"input_tokens BETWEEN 1 AND {MAX_TOKENS}"
            f" AND max_output_tokens BETWEEN 1 AND {MAX_TOKENS}",
            name="tokens_range",
        ),
        CheckConstraint(
            "expires_at > created_at AND isfinite(expires_at)",
            name="expires_after_creation",
        ),
        # For whoever cleans up after a crash: the open ones, oldest first.
        # What a run has used is asked before every call.
        Index("ix_budget_reservations_review_run_id", "review_run_id"),
        Index(
            "ix_budget_reservations_open",
            "expires_at",
            postgresql_where=text("status IN ('reserved', 'dispatched')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # The run the call belongs to. No foreign key: runs are deleted after a
    # while, the record of the money stays.
    review_run_id: Mapped[int | None] = mapped_column(BigInteger)

    model_price_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("model_prices.id", ondelete="RESTRICT")
    )
    global_month_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("budget_periods.id", ondelete="RESTRICT"), index=True
    )
    global_day_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("budget_periods.id", ondelete="RESTRICT"), index=True
    )
    account_month_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("budget_periods.id", ondelete="RESTRICT"), index=True
    )

    # Measured before the call, and the limit sent with it.
    input_tokens: Mapped[int] = mapped_column(Integer)
    max_output_tokens: Mapped[int] = mapped_column(Integer)
    reserved_usd: Mapped[Decimal] = mapped_column(USD)

    status: Mapped[str] = mapped_column(String(16), server_default=text("'reserved'"))
    # What it did cost. Can be more than was reserved; then that is the truth.
    charged_usd: Mapped[Decimal | None] = mapped_column(USD)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    # From here on nobody is waiting for the call any more.
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Input that came from the cache or was written to it is part of the input.
    used_input_tokens: Mapped[int | None] = mapped_column(Integer)
    used_cached_input_tokens: Mapped[int | None] = mapped_column(Integer)
    used_cache_write_tokens: Mapped[int | None] = mapped_column(Integer)
    used_output_tokens: Mapped[int | None] = mapped_column(Integer)
    # How we know that nothing was charged (``app.core.no_contact``).
    no_charge_reason: Mapped[str | None] = mapped_column(String(32))
