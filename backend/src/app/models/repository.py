"""One row per GitHub repository the App can (or could) access.

Not to be confused with ``app.repositories``, the data-access layer: this is
the table of *GitHub* repositories.

Two switches decide what CodeSage does with a repository, and both are OFF
until a person turns them on:

- ``reviews_enabled``: an administrator of the repository switched the
  AI reviews on. It can only be on while the repository has an unrevoked
  consent, and it goes off the moment that consent ends (two triggers,
  migration 0008). On its own it decides nothing: whether a review may
  run is asked through ``app.repositories.reviews``, which also needs the
  consent to be for the text that is current today.
- ``sandbox_approved``: an admin approved running its tests (Phase 9).

``private`` is what GitHub LAST TOLD us and can be old. Before code of a repository is
run, GitHub is asked (``app.services.sandbox_runs``).

No webhook can switch either of them on.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Repository(Base):
    __tablename__ = "repositories"
    __table_args__ = (
        # The database itself refuses a removed repository that still has a
        # switch on, whatever the code does.
        CheckConstraint(
            "removed_at IS NULL OR (NOT reviews_enabled AND NOT sandbox_approved)",
            name="removed_has_nothing_enabled",
        ),
        CheckConstraint(
            "(visibility_github_at IS NULL) = (visibility_received_at IS NULL)",
            name="visibility_clock_is_complete",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # GitHub's id of the repository. It survives renames and transfers.
    github_repository_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    # RESTRICT: an installation that still has repositories cannot be deleted.
    installation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("installations.id", ondelete="RESTRICT"), index=True
    )
    # "owner/name" as GitHub last told us. A label, not an identifier.
    full_name: Mapped[str] = mapped_column(String(300))
    private: Mapped[bool] = mapped_column(Boolean)

    reviews_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    sandbox_approved: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    # The last time an administrator switched the reviews off. A request
    # to switch them on that GitHub confirmed BEFORE this moment is too
    # old to be used after it.
    reviews_disabled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )

    # How often the reviews were switched on. Counted by the database (a
    # trigger, migration 0010); what code writes here is ignored. Two events
    # with the same number arrived under the same switching on.
    reviews_switch_on_number: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0")
    )

    # Set when the App lost access to the repository.
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The clock of the newest "access granted" or "access removed" event
    # that was applied to this row (see Installation.suspension_github_at).
    access_github_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    access_received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # The clock of the newest word on ``private`` alone: a "publicized" or
    # "privatized", or an answer of GitHub. None: only access events spoke of it.
    visibility_github_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    visibility_received_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    # A consent, or an answer of GitHub to base one on, counts only if it is
    # YOUNGER than this: up to here, an event says, the repository was away
    # or the App suspended. Our own clock. It only moves forward.
    agreements_void_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), onupdate=text("now()")
    )
