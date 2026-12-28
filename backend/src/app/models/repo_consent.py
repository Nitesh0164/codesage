"""Who allowed AI reviews for a repository, for which text, and until when.

Reviews send changed code to OpenAI's API. That needs the explicit consent
of somebody who administers the repository. One row here is one such
consent: it is written when the administrator accepts the consent text and
it is never deleted.

**No row, no consent.** A repository starts without a row, so reviews are
off for every repository until somebody acts.

**A row alone is not consent either.** It counts only while ALL of these
hold (``app.repositories.consents.active_consents`` checks them together):

    it was not revoked                        (revoked_at IS NULL)
    it is for the text shown today            (consent_text_version)
    the repository still belongs to the installation that had it when
    consent was given                         (installation_id)
    the repository is not removed, its installation neither suspended
    nor uninstalled

**How a consent ends.** ``revoked_at`` is set, once, together with a
reason:

    user                 an administrator withdrew it (revoked_by_user_id)
    superseded           a new consent for a newer text replaced it
    repository_removed   the repository was removed from the installation
    repository_moved     the repository now belongs to another installation
    installation_ended   the App was uninstalled
    installation_suspended   the App was suspended (migration ``0007``)

**It never comes back.** A trigger (migration ``0006``) refuses every
change to a row except recording its revocation, refuses any change to a
revoked row and refuses to delete a row. A repository that returns, an
installation whose suspension is lifted, or a text version that is
configured again, needs a NEW consent.

At most one row per repository is unrevoked (a partial unique index). That
index is also what makes two administrators consenting at the same moment
safe: the second insert finds the first.

Foreign keys are RESTRICT: a consent record keeps what it points to from
being deleted. (Repositories, installations and users are marked, not
deleted, in normal operation.)
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.consent_text import VERSION_PATTERN
from app.models.base import Base

# Why a consent ended. The names are what the column may hold.
REVOKE_REASONS: tuple[str, ...] = (
    "user",
    "superseded",
    "repository_removed",
    "repository_moved",
    "installation_ended",
    "installation_suspended",
)


class RepoConsent(Base):
    __tablename__ = "repo_consents"
    __table_args__ = (
        CheckConstraint(
            f"consent_text_version ~ '{VERSION_PATTERN}'",
            name="version_looks_like_a_version",
        ),
        CheckConstraint(
            "revoke_reason IN ('user', 'superseded', 'repository_removed', "
            "'repository_moved', 'installation_ended', 'installation_suspended')",
            name="revoke_reason_known",
        ),
        # Revoked means: a time AND a reason. Never one without the other.
        CheckConstraint(
            "(revoked_at IS NULL) = (revoke_reason IS NULL)",
            name="revocation_is_complete",
        ),
        CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= granted_at",
            name="revoked_after_granted",
        ),
        # A person is named exactly when a person withdrew the consent.
        CheckConstraint(
            "(revoked_by_user_id IS NOT NULL) = (revoke_reason IS NOT NULL "
            "AND revoke_reason = 'user')",
            name="only_a_withdrawal_names_a_user",
        ),
        # At most one consent per repository that was not revoked.
        Index(
            "uq_repo_consents_unrevoked_repository",
            "repository_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    repository_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("repositories.id", ondelete="RESTRICT"), index=True
    )
    # The installation the repository belonged to when consent was given.
    # A repository that moves to another owner does not take consent along.
    installation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("installations.id", ondelete="RESTRICT"), index=True
    )

    # Who agreed: CodeSage's user and, as the stable identity, the numeric
    # GitHub id of that account at that moment.
    granted_by_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="RESTRICT")
    )
    granted_by_github_user_id: Mapped[int] = mapped_column(BigInteger)
    # To which text (a key of app.core.consent_text.CONSENT_TEXTS).
    consent_text_version: Mapped[str] = mapped_column(String(8))
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set only for reason "user"; every other reason is the system's.
    revoked_by_user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="RESTRICT")
    )
    revoke_reason: Mapped[str | None] = mapped_column(String(24))
