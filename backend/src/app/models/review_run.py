"""What became of a pull request event: one row per event worth a record.

A row says why an event was NOT reviewed, or how far its review has come:

    skipped_no_consent    no consent that counts for this event
    skipped_reviews_off   there was one, and nobody had switched the
                          reviews on
    quota_blocked         allowed, but the account has no review left
    queued, running       a review that is still to come, or under way
    completed             reviewed
    not_reviewed          accepted, but then there was nothing to review or it
                          was not allowed any more (``end_reason``)
    failed                something went wrong (``end_reason``)
    superseded            a newer event of the same pull request took over

A run only goes forward: a trigger refuses to reopen one that has ended.

A queued run is no permission: whether it may be processed is asked again before
every outside call (``app.repositories.review_runs.may_process_run``).

**A run belongs to a repository AND to the installation it was recorded
under.** GitHub's id of a repository survives a transfer to another owner,
and so does its row in ``repositories``: only ``installation_id`` changes
there. A run that named nothing but the repository would therefore show the
former owner's history to the new one. So every run keeps the
``installation_id`` of its own day, no code ever changes it, and a user is
only shown runs whose installation is the repository's present one
(``app.repositories.review_runs``).

**What is deliberately not here:** the title of the pull request, its
branch, its author, anything of its code. For an event without consent CodeSage
records THAT it was skipped, and copies nothing out of the repository to do so;
the commits are written only once a review has asked GitHub for them. The number
is enough to find the pull request on GitHub, for whoever may see it there.

**``delivery_id``** is GitHub's id of the webhook delivery. It is unique:
whatever is delivered twice or tried again is still one run. It is not a
foreign key, because delivery records are deleted after 30 days and the run
stays.

**Foreign keys are CASCADE**, unlike those of a consent: a run is a line in
the log of its repository and proves nothing about anybody. In normal
operation repositories and installations are marked, never deleted; the one
thing that deletes them is the clean-up of the manual check
(``app.services.synthetic``), and its runs have to go with them.
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ReviewRunStatus(StrEnum):
    # No consent that was there when the event arrived and still counts.
    SKIPPED_NO_CONSENT = "skipped_no_consent"
    # A consent that counts, and the reviews are switched off.
    SKIPPED_REVIEWS_OFF = "skipped_reviews_off"
    # It may be reviewed, but the account has used up its reviews (4.5).
    QUOTA_BLOCKED = "quota_blocked"
    # A real review.
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    # A newer commit of the same pull request came before it was finished.
    SUPERSEDED = "superseded"
    NOT_REVIEWED = "not_reviewed"


class RunEnd(StrEnum):
    """Why an accepted run ended without a review."""

    # --- not_reviewed: nobody did anything wrong
    # Consent or the switch ended, or the repository moved.
    NOT_AUTHORIZED = "not_authorized"
    # It waited too long. The pull request may be long done.
    TOO_OLD = "too_old"
    PULL_REQUEST_CLOSED = "pull_request_closed"
    # The same commits were reviewed already (reopened, marked as ready, ...).
    ALREADY_REVIEWED = "already_reviewed"
    TOO_LARGE = "too_large"
    # No Python file was changed that may be looked at.
    NOTHING_TO_REVIEW = "nothing_to_review"
    # The AI is switched off. A simulated answer is not shown to anybody.
    AI_OFF = "ai_off"
    # --- failed
    GITHUB_UNAVAILABLE = "github_unavailable"
    GITHUB_REFUSED = "github_refused"
    # Something was pushed each time the list of files was read.
    KEPT_CHANGING = "kept_changing"
    TIMED_OUT = "timed_out"
    INTERNAL_ERROR = "internal_error"
    # The worker was stopped while it was under way.
    INTERRUPTED = "interrupted"
    # There is nobody who reviews. (Only in tests and in rows from before Phase 6.)
    NO_REVIEWER = "no_reviewer"
    # No budget, no price, no key, or the emergency stop. Nothing was sent.
    AI_UNAVAILABLE = "ai_unavailable"
    # It was asked, and there is not one usable answer.
    AI_FAILED = "ai_failed"
    # Reviewed and stored, but GitHub did not take all of it.
    NOT_PUBLISHED = "not_published"

    @property
    def status(self) -> ReviewRunStatus:
        if self in _NOBODYS_FAULT:
            return ReviewRunStatus.NOT_REVIEWED
        return ReviewRunStatus.FAILED


_NOBODYS_FAULT = frozenset(
    {
        RunEnd.NOT_AUTHORIZED,
        RunEnd.TOO_OLD,
        RunEnd.PULL_REQUEST_CLOSED,
        RunEnd.ALREADY_REVIEWED,
        RunEnd.TOO_LARGE,
        RunEnd.NOTHING_TO_REVIEW,
        RunEnd.AI_OFF,
    }
)


# What counts toward the quota of an account: a review that was accepted, however
# it ended (but for one that was never started, ``RunEnd.TOO_OLD``). A failed one may
# have cost money, and so may a superseded one.
COUNTED = frozenset(
    {
        ReviewRunStatus.QUEUED,
        ReviewRunStatus.RUNNING,
        ReviewRunStatus.COMPLETED,
        ReviewRunStatus.FAILED,
        ReviewRunStatus.SUPERSEDED,
        # Otherwise anybody could make CodeSage read one pull request after the
        # other, without an end.
        ReviewRunStatus.NOT_REVIEWED,
    }
)


class ReviewRun(Base):
    __tablename__ = "review_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('skipped_no_consent', 'skipped_reviews_off', "
            "'quota_blocked', 'queued', 'running', 'completed', 'failed', "
            "'superseded', 'not_reviewed')",
            name="status_known",
        ),
        CheckConstraint(
            "(end_reason IS NOT NULL) = (status IN ('failed', 'not_reviewed'))",
            name="no_review_has_a_reason",
        ),
        CheckConstraint(
            "(files_reviewed IS NULL AND files_left_out IS NULL)"
            " OR (files_reviewed IS NOT NULL AND files_left_out IS NOT NULL"
            " AND files_reviewed >= 0 AND files_left_out >= 0)",
            name="files_counted_together",
        ),
        CheckConstraint("pull_request_number > 0", name="pull_request_number_positive"),
        # No review, and no comment about one, without the consent and the
        # switch that were in effect when the event arrived.
        CheckConstraint(
            "status IN ('skipped_no_consent', 'skipped_reviews_off')"
            " OR (authorized_consent_id IS NOT NULL"
            " AND authorized_switch_on_number IS NOT NULL)",
            name="a_review_was_authorized",
        ),
        # The one question a user asks: the newest runs of this repository
        # under its present installation.
        Index(
            "ix_review_runs_repository_id_installation_id_id",
            "repository_id",
            "installation_id",
            "id",
        ),
        # How many reviews an account had today and this month.
        Index(
            "ix_review_runs_installation_id_created_at", "installation_id", "created_at"
        ),
        # The other runs of the same pull request.
        Index(
            "ix_review_runs_repository_id_pull_request_number",
            "repository_id",
            "pull_request_number",
        ),
        Index(
            "ix_review_runs_open",
            "id",
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    repository_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("repositories.id", ondelete="CASCADE")
    )
    # The installation the repository belonged to when the run was recorded.
    installation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("installations.id", ondelete="CASCADE")
    )
    delivery_id: Mapped[str] = mapped_column(String(64), unique=True)
    pull_request_number: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32))
    # When the delivery reached us for the first time: the moment the
    # consent had to be there already.
    event_received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    # The snapshot of the event (``webhook_deliveries``), copied because a delivery
    # is deleted after 30 days. A trigger refuses every change, as it does for
    # whose run this is. A skipped run has none.
    authorized_consent_id: Mapped[int | None] = mapped_column(BigInteger)
    authorized_switch_on_number: Mapped[int | None] = mapped_column(Integer)
    # When the comment about a used-up quota was claimed. Set BEFORE it is
    # posted: rather none than two of them.
    notice_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The commits that are reviewed, asked from GitHub when the run started.
    # Written once (trigger).
    head_sha: Mapped[str | None] = mapped_column(String(64))
    base_sha: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # A ``RunEnd``, for failed and not_reviewed.
    end_reason: Mapped[str | None] = mapped_column(String(32))
    # How many of the changed files were looked at, and how many were not. Both or
    # none: older runs do not have them.
    files_reviewed: Mapped[int | None] = mapped_column(Integer)
    files_left_out: Mapped[int | None] = mapped_column(Integer)
