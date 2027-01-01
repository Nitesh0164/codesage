"""How much may be spent in a period, and how much is gone or promised.

Three rows matter for every AI call: this month and this day for everybody
(``global``), and this month for the account whose repository is reviewed
(``account``). Days and months are UTC.

``spent_usd`` is what calls did cost. ``reserved_usd`` is what calls under way
can still cost at most. A call may start only while

    spent + reserved + its own worst case <= limit

holds for all three. The database has the last word (triggers, migration
``0011``): ``reserved_usd`` cannot grow above the limit, and at COMMIT both
amounts have to equal the sums over the reservations of the period. So a
reservation that was not counted here cannot be committed.
``spent`` alone may pass the limit, because the truth about a cost has to be
written down also when it is unpleasant. It never goes down.

``limit_usd`` is copied from the settings when the period starts. A changed
setting counts from the next period on. The running period can be lowered by
hand (a typing mistake, an emergency), never raised.

**An account is GitHub's id of the user or organisation**, not one of our
installations: removing the App and installing it again must not open a fresh
budget. That is also why it is no foreign key.
"""

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Identity,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.money import MAX_USD, USD_DIGITS, USD_PLACES
from app.models.base import Base

USD = Numeric(USD_DIGITS, USD_PLACES)


class BudgetScope(StrEnum):
    GLOBAL = "global"
    ACCOUNT = "account"


class BudgetPeriodKind(StrEnum):
    DAY = "day"
    MONTH = "month"


class BudgetPeriod(Base):
    __tablename__ = "budget_periods"
    __table_args__ = (
        CheckConstraint(
            "(scope = 'global' AND period IN ('day', 'month')"
            " AND github_account_id IS NULL)"
            " OR (scope = 'account' AND period = 'month'"
            " AND github_account_id IS NOT NULL AND github_account_id > 0)",
            name="scope_and_period_known",
        ),
        CheckConstraint(
            "isfinite(starts_on)"
            " AND (period <> 'month' OR extract(day FROM starts_on) = 1)",
            name="month_starts_on_the_first",
        ),
        CheckConstraint(
            f"limit_usd > 0 AND limit_usd <= {MAX_USD}"
            f" AND spent_usd >= 0 AND spent_usd <= {MAX_USD}"
            f" AND reserved_usd >= 0 AND reserved_usd <= {MAX_USD}",
            name="amounts_usable",
        ),
        # NULLS NOT DISTINCT: the global rows have no account, and there may
        # still be only one of each.
        UniqueConstraint(
            "scope",
            "period",
            "starts_on",
            "github_account_id",
            name="uq_budget_periods_scope_period_starts_on_account",
            postgresql_nulls_not_distinct=True,
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    scope: Mapped[str] = mapped_column(String(16))
    period: Mapped[str] = mapped_column(String(16))
    # The UTC day, or the first day of the UTC month.
    starts_on: Mapped[date] = mapped_column(Date)
    github_account_id: Mapped[int | None] = mapped_column(BigInteger)

    limit_usd: Mapped[Decimal] = mapped_column(USD)
    spent_usd: Mapped[Decimal] = mapped_column(USD, server_default=text("0"))
    reserved_usd: Mapped[Decimal] = mapped_column(USD, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
