"""One row per installation of the GitHub App on an account.

An installation is never deleted here. Uninstalling sets ``uninstalled_at``
and that is final: GitHub gives a new id to a later re-install, so no event
may ever bring an uninstalled row back to life.
"""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Identity, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Installation(Base):
    __tablename__ = "installations"
    __table_args__ = (
        CheckConstraint(
            "repository_selection IN ('all', 'selected')",
            name="repository_selection_known",
        ),
        # The two halves of the suspension clock exist together or not at all.
        CheckConstraint(
            "(suspension_github_at IS NULL) = (suspension_received_at IS NULL)",
            name="suspension_clock_complete",
        ),
    )

    # Our own id. Other tables point at this, not at GitHub's number.
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # GitHub's id of the installation.
    github_installation_id: Mapped[int] = mapped_column(BigInteger, unique=True)

    # The account (user or organisation) the App is installed on.
    account_id: Mapped[int] = mapped_column(BigInteger)
    account_login: Mapped[str] = mapped_column(String(255))
    account_type: Mapped[str] = mapped_column(String(32))
    # "all" repositories of the account, or only "selected" ones.
    repository_selection: Mapped[str] = mapped_column(String(16))
    # GitHub's own `updated_at` of the newest event whose account data and
    # repository selection were stored.
    github_updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The "clock" of the newest suspend / unsuspend event that was applied:
    # GitHub's timestamp first, our time of arrival as the tie-breaker. An
    # event with an older clock is stale and must not change the state.
    suspension_github_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    suspension_received_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )

    uninstalled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), onupdate=text("now()")
    )

    @property
    def is_active(self) -> bool:
        """May CodeSage act for this installation right now?"""
        return self.uninstalled_at is None and self.suspended_at is None
