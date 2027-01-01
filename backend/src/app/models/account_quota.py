"""How many reviews an account may have per UTC day and month.

An account is GitHub's id of the user or organisation (see
``app.models.budget_period``). Only stored here; Phase 4.5 enforces it. Zero
is allowed: no reviews.
"""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Integer, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class AccountQuota(Base):
    __tablename__ = "account_quotas"
    __table_args__ = (
        CheckConstraint("github_account_id > 0", name="github_account_id_positive"),
        CheckConstraint(
            "reviews_per_day >= 0 AND reviews_per_day <= reviews_per_month",
            name="reviews_usable",
        ),
    )

    github_account_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    reviews_per_day: Mapped[int] = mapped_column(Integer)
    reviews_per_month: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), onupdate=text("now()")
    )
