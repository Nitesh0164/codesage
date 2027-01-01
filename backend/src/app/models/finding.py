"""What a review said about one place in the code (``app.review.findings``).

A finding belongs to a run, and through it to a repository AND an installation (see
``app.models.review_run``): after a transfer the new owner is not shown what was
found in the former owner's code.

**Four columns may quote the repository**: ``title``, ``message``, ``suggestion`` and
``snippet``. They are deleted after 30 days, all four at once, and the row says when
(``code_purged_at``). What stays says where and how bad it was, without the code. The
check ``purged_as_a_whole`` leaves nothing in between: no row can claim to be purged
while it still holds code.

``fingerprint`` is the same for the same finding after the next push. Two findings
of one run may share it (two equal lines), so it is not unique.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Double,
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

MAX_PATH = 1_024
MAX_RULE = 64
MAX_TITLE = 200
MAX_MESSAGE = 2_000
MAX_SUGGESTION = 4_000
MAX_SNIPPET = 2_000
MAX_SNIPPET_LINES = 5


class StoredFinding(Base):
    __tablename__ = "findings"
    __table_args__ = (
        CheckConstraint("line > 0 AND end_line >= line", name="lines_in_order"),
        CheckConstraint(
            "severity IN ('critical', 'high', 'medium', 'low')", name="severity_known"
        ),
        CheckConstraint(
            "category IN ('bug', 'security', 'performance', 'maintainability')",
            name="category_known",
        ),
        CheckConstraint("source IN ('model', 'ruff', 'bandit')", name="source_known"),
        # NaN is greater than every number here, so it is refused as well.
        CheckConstraint("confidence BETWEEN 0 AND 1", name="confidence_in_range"),
        CheckConstraint("fingerprint ~ '^[0-9a-f]{64}$'", name="fingerprint_is_sha256"),
        CheckConstraint("char_length(path) BETWEEN 1 AND 1024", name="path_length"),
        CheckConstraint("char_length(rule) BETWEEN 1 AND 64", name="rule_length"),
        CheckConstraint("char_length(title) BETWEEN 1 AND 200", name="title_length"),
        CheckConstraint(
            "char_length(message) BETWEEN 1 AND 2000", name="message_length"
        ),
        CheckConstraint("char_length(suggestion) <= 4000", name="suggestion_length"),
        CheckConstraint(
            "char_length(snippet) <= 2000"
            " AND regexp_count(snippet, '\\r\\n|\\r|\\n') < 5",
            name="snippet_is_short",
        ),
        CheckConstraint(
            "(code_purged_at IS NULL AND title IS NOT NULL AND message IS NOT NULL)"
            " OR (code_purged_at IS NOT NULL AND title IS NULL AND message IS NULL"
            " AND suggestion IS NULL AND snippet IS NULL)",
            name="purged_as_a_whole",
        ),
        Index("ix_findings_review_run_id_id", "review_run_id", "id"),
        # What the daily clean-up still has to purge.
        Index(
            "ix_findings_with_code",
            "created_at",
            postgresql_where=text("code_purged_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    review_run_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("review_runs.id", ondelete="CASCADE")
    )
    path: Mapped[str] = mapped_column(Text)
    line: Mapped[int] = mapped_column(Integer)
    end_line: Mapped[int] = mapped_column(Integer)
    severity: Mapped[str] = mapped_column(String(16))
    category: Mapped[str] = mapped_column(String(16))
    source: Mapped[str] = mapped_column(String(16))
    confidence: Mapped[float] = mapped_column(Double)
    rule: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    message: Mapped[str | None] = mapped_column(Text)
    suggestion: Mapped[str | None] = mapped_column(Text)
    snippet: Mapped[str | None] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    code_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
