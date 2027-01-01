"""A test that the model wrote for one changed function, or why there is none
(``app.testgen``).

It belongs to a run, and through it to a repository AND an installation, like a finding
(``app.models.finding``): a new owner is not shown what was written for the former one.

**``code`` is for the sandbox only.** Nothing here runs it. It quotes the repository, so
it is deleted after 30 days and the row says when (``code_purged_at``). The hash stays:
it is of exactly the text that was stored, and tells later which one a result was about.

``generated`` says that a text passed the validator, not that the test is any good. What
comes out of the sandbox (Phase 9) is a state of its own, for which a later migration
replaces ``status_known``. The other checks hold for such a state as they are.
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
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

MAX_TEST_PATH = 1_024
# ``Class.method``, each part with at most 100 characters.
MAX_TEST_NAME = 201
# The validator accepts 8,000 bytes. Where a short password was, there is now a longer
# mark.
MAX_TEST_CODE = 40_000
# Written once, and repaired once.
MAX_ATTEMPTS = 2


class GeneratedTestStatus(StrEnum):
    GENERATED = "generated"
    # ``reason`` says why.
    NOT_GENERATED = "not_generated"


class NoTestReason(StrEnum):
    """The words of ``app.testgen.generate.NoTest``, which explains them."""

    NO_ROOM = "no_room"
    NO_ANSWER = "no_answer"
    NOT_ASKED = "not_asked"
    SIMULATED = "simulated"
    UNUSABLE = "unusable"
    DECLINED = "declined"
    REJECTED = "rejected"


class StoredTest(Base):
    __tablename__ = "generated_tests"
    __table_args__ = (
        CheckConstraint("char_length(path) BETWEEN 1 AND 1024", name="path_length"),
        CheckConstraint("char_length(name) BETWEEN 1 AND 201", name="name_length"),
        CheckConstraint("line > 0", name="line_positive"),
        CheckConstraint(
            "status IN ('generated', 'not_generated')", name="status_known"
        ),
        CheckConstraint(
            "reason IN ('no_room', 'no_answer', 'not_asked', 'simulated', 'unusable', "
            "'declined', 'rejected')",
            name="reason_known",
        ),
        CheckConstraint(
            "(reason IS NOT NULL) = (status = 'not_generated')",
            name="no_test_has_a_reason",
        ),
        CheckConstraint(
            "attempts BETWEEN 0 AND 2 AND (attempts > 0 OR status = 'not_generated')",
            name="attempts_in_range",
        ),
        CheckConstraint("char_length(code) BETWEEN 1 AND 40000", name="code_length"),
        CheckConstraint("code_sha256 ~ '^[0-9a-f]{64}$'", name="code_is_sha256"),
        CheckConstraint(
            "(code_sha256 IS NULL) = (status = 'not_generated')",
            name="a_test_has_a_hash",
        ),
        # A test has its code until that is deleted. Without a test there is neither.
        CheckConstraint(
            "(code_sha256 IS NULL AND code IS NULL AND code_purged_at IS NULL)"
            " OR (code_sha256 IS NOT NULL"
            " AND (code IS NULL) = (code_purged_at IS NOT NULL))",
            name="code_or_purged",
        ),
        Index("ix_generated_tests_review_run_id_id", "review_run_id", "id"),
        # What the clean-up still has to purge.
        Index(
            "ix_generated_tests_with_code",
            "created_at",
            postgresql_where=text("code IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    review_run_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("review_runs.id", ondelete="CASCADE")
    )
    # The function it is for: its file, its name, and the line of its ``def``.
    path: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    line: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32))
    # A ``NoTestReason``.
    reason: Mapped[str | None] = mapped_column(String(32))
    # How often the model was asked for it.
    attempts: Mapped[int] = mapped_column(Integer)
    code: Mapped[str | None] = mapped_column(Text)
    code_sha256: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    code_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
