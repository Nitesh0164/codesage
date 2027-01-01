"""One row per tool the model had run during a review: the trace of an agent.

It answers "what did it look at?" without showing it: which tool, which lines of
which file, how it went, and a hash of the result. No content and no arguments.

The model writes the arguments of a call itself, perhaps because text in the
repository told it to. So of a call that was ``refused`` (no such tool, arguments
that make no sense, a file it may not read) neither the path nor the lines are
stored, and the tool is ``unknown`` if there is none of that name.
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


class ToolName(StrEnum):
    GET_DIFF = "get_diff"
    READ_FILE = "read_file"
    SEARCH_REPO = "search_repo"
    RUN_LINTER = "run_linter"
    RUN_SECURITY_SCAN = "run_security_scan"
    UNKNOWN = "unknown"


class ToolOutcome(StrEnum):
    OK = "ok"
    # It was never run.
    REFUSED = "refused"
    FAILED = "failed"
    TIMED_OUT = "timed_out"


class ToolCallRecord(Base):
    __tablename__ = "tool_calls"
    __table_args__ = (
        CheckConstraint("step > 0", name="step_positive"),
        CheckConstraint(
            "tool IN ('get_diff', 'read_file', 'search_repo', 'run_linter', "
            "'run_security_scan', 'unknown')",
            name="tool_known",
        ),
        CheckConstraint(
            "outcome IN ('ok', 'refused', 'failed', 'timed_out')", name="outcome_known"
        ),
        CheckConstraint("tool <> 'unknown' OR outcome = 'refused'", name="unknown_ran"),
        CheckConstraint(
            "outcome <> 'refused' OR (path IS NULL AND line_start IS NULL)",
            name="refused_says_nothing",
        ),
        CheckConstraint("char_length(path) BETWEEN 1 AND 1024", name="path_length"),
        CheckConstraint(
            "(line_start IS NULL AND line_end IS NULL)"
            " OR (path IS NOT NULL AND line_start IS NOT NULL AND line_end IS NOT NULL"
            " AND line_start > 0 AND line_end >= line_start)",
            name="lines_of_a_file",
        ),
        CheckConstraint(
            "(result_sha256 IS NOT NULL) = (outcome = 'ok')", name="result_when_ok"
        ),
        CheckConstraint("result_sha256 ~ '^[0-9a-f]{64}$'", name="result_is_sha256"),
        CheckConstraint("duration_ms >= 0", name="duration_not_negative"),
        Index("ix_tool_calls_review_run_id_id", "review_run_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    review_run_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("review_runs.id", ondelete="CASCADE")
    )
    # Which answer of the model asked for it, from 1. One answer may ask for more
    # than one.
    step: Mapped[int] = mapped_column(Integer)
    tool: Mapped[str] = mapped_column(String(32))
    path: Mapped[str | None] = mapped_column(Text)
    line_start: Mapped[int | None] = mapped_column(Integer)
    line_end: Mapped[int | None] = mapped_column(Integer)
    result_sha256: Mapped[str | None] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(16))
    duration_ms: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
