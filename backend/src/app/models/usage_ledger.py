"""One row per call to a language model: what it was for and how it went.

The money is not here. It is in ``budget_reservations``, where the database
keeps it balanced with the budgets; a second copy could only disagree. A row
points to its reservation, and whoever shows the cost joins the two.

A simulated answer (``FakeProvider``) has no reservation and did cost nothing.
It can never be taken for a real one: the check below ties the two together.

Nothing of what was sent or answered is here: no code, no prompt, no text.
Ids, numbers and fixed words only.

``repository_id`` and ``review_run_id`` are no foreign keys: the record of what
was spent stays when a repository goes.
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


class LlmProvider(StrEnum):
    OPENAI = "openai"
    FAKE = "fake"


class LlmTask(StrEnum):
    REVIEW = "review"
    TESTS = "tests"


class LlmOutcome(StrEnum):
    ANSWERED = "answered"
    # It reached ``max_output_tokens``. What it used is charged all the same.
    TRUNCATED = "truncated"
    # An HTTP status other than 2xx.
    HTTP_ERROR = "http_error"
    TIMEOUT = "timeout"
    CONNECTION_LOST = "connection_lost"
    NEVER_CONNECTED = "never_connected"
    # An answer whose content or usage makes no sense.
    UNUSABLE = "unusable"


class UsageEntry(Base):
    __tablename__ = "usage_ledger"
    __table_args__ = (
        CheckConstraint(
            "(provider = 'openai' AND reservation_id IS NOT NULL)"
            " OR (provider = 'fake' AND reservation_id IS NULL)",
            name="real_calls_have_a_reservation",
        ),
        CheckConstraint("task IN ('review', 'tests')", name="task_known"),
        CheckConstraint(
            "outcome IN ('answered', 'truncated', 'http_error', 'timeout', "
            "'connection_lost', 'never_connected', 'unusable')",
            name="outcome_known",
        ),
        CheckConstraint(
            "(outcome = 'http_error' AND http_status IS NOT NULL"
            " AND http_status BETWEEN 100 AND 599)"
            " OR (outcome <> 'http_error' AND http_status IS NULL)",
            name="http_status_when_error",
        ),
        CheckConstraint("duration_ms >= 0", name="duration_not_negative"),
        Index("ix_usage_ledger_review_run_id", "review_run_id"),
        Index("ix_usage_ledger_repository_id_id", "repository_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    reservation_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("budget_reservations.id"), unique=True
    )
    repository_id: Mapped[int] = mapped_column(BigInteger)
    review_run_id: Mapped[int] = mapped_column(BigInteger)
    provider: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(100))
    task: Mapped[str] = mapped_column(String(16))
    reasoning_effort: Mapped[str] = mapped_column(String(16))
    outcome: Mapped[str] = mapped_column(String(32))
    http_status: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
