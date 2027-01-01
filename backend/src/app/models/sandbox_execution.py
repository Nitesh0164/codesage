"""One attempt to run one generated test in the sandbox (``app.sandbox``).

It belongs to a run, and through it to a repository AND an installation, like the test.

**A row is written before the first container starts** (``started``), one for each test
of the run. So a run is executed once: whoever comes second finds the rows, also after a
crash. What nobody finished becomes ``interrupted`` and is not tried again.

Attempt 2 is the test after its one repair. Attempt 1 is then ``repaired``, and says why
it had failed.

**``output`` and ``code`` quote the repository**: what pytest said about the tests that
failed, and the repaired test. Both without secrets, and deleted after 30 days
(``purged_at``). The hashes stay.

``kept`` and ``regression_candidate`` are claims of the code under test and no proof
(see ``app.sandbox``). Nothing commits a test because of them.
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
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

MAX_OUTPUT = 6_000


class SandboxOutcome(StrEnum):
    STARTED = "started"
    # Nobody knows how it ended: a stop, a crash, a time limit of ours.
    INTERRUPTED = "interrupted"
    # Attempt 1 only. It failed, and there is an attempt 2.
    REPAIRED = "repaired"
    # The three verdicts of ``app.sandbox.execute``.
    KEPT = "kept"
    REGRESSION_CANDIDATE = "regression_candidate"
    DISCARDED = "discarded"


class SandboxReason(StrEnum):
    """The words of ``app.sandbox.execute.Reason``, which explains them, and one."""

    PASSED = "passed"
    EXPECTATION_NOT_MET = "expectation_not_met"
    CODE_CRASHED = "code_crashed"
    TEST_BROKEN = "test_broken"
    MISSING_IN_SANDBOX = "missing_in_sandbox"
    TIMED_OUT = "timed_out"
    OUT_OF_MEMORY = "out_of_memory"
    ODD_REPORT = "odd_report"
    PACKAGES_FAILED = "packages_failed"
    NOT_RUNNABLE = "not_runnable"
    NOT_REPAIRED = "not_repaired"
    NOT_ALLOWED = "not_allowed"
    ENGINE_FAILED = "engine_failed"
    # GitHub did not give us the files of the repository.
    NO_SOURCE = "no_source"


class SandboxLimit(StrEnum):
    """Which limit ended a container."""

    TIME = "time"
    MEMORY = "memory"


class SandboxExecution(Base):
    __tablename__ = "sandbox_executions"
    __table_args__ = (
        UniqueConstraint("generated_test_id", "attempt"),
        CheckConstraint("attempt BETWEEN 1 AND 2", name="attempt_in_range"),
        CheckConstraint(
            "outcome IN ('started', 'interrupted', 'repaired', 'kept', "
            "'regression_candidate', 'discarded')",
            name="outcome_known",
        ),
        CheckConstraint(
            "reason IN ('passed', 'expectation_not_met', 'code_crashed', "
            "'test_broken', 'missing_in_sandbox', 'timed_out', 'out_of_memory', "
            "'odd_report', "
            "'packages_failed', 'not_runnable', 'not_repaired', 'not_allowed', "
            "'engine_failed', 'no_source')",
            name="reason_known",
        ),
        CheckConstraint(
            "(reason IS NULL) = (outcome IN ('started', 'interrupted'))",
            name="an_end_has_a_reason",
        ),
        CheckConstraint(
            "(outcome = 'kept') = (reason IS NOT NULL AND reason = 'passed')",
            name="kept_has_passed",
        ),
        CheckConstraint(
            "(finished_at IS NULL) = (outcome = 'started')", name="finished_or_started"
        ),
        # The second one is written when it is over, and there is no third.
        CheckConstraint(
            "attempt = 1 OR outcome NOT IN ('started', 'repaired')",
            name="repaired_once",
        ),
        CheckConstraint(
            "outcome <> 'regression_candidate' OR output_sha256 IS NOT NULL",
            name="a_candidate_has_evidence",
        ),
        CheckConstraint("limit_hit IN ('time', 'memory')", name="limit_known"),
        CheckConstraint(
            "duration_ms >= 0 AND install_ms >= 0", name="durations_not_negative"
        ),
        CheckConstraint("code_sha256 ~ '^[0-9a-f]{64}$'", name="code_is_sha256"),
        CheckConstraint("source_sha256 ~ '^[0-9a-f]{64}$'", name="source_is_sha256"),
        CheckConstraint("output_sha256 ~ '^[0-9a-f]{64}$'", name="output_is_sha256"),
        CheckConstraint("char_length(output) BETWEEN 1 AND 6000", name="output_length"),
        CheckConstraint("char_length(code) BETWEEN 1 AND 40000", name="code_length"),
        # The code of attempt 1 is in ``generated_tests``.
        CheckConstraint(
            "(purged_at IS NULL AND (output IS NULL) = (output_sha256 IS NULL)"
            " AND (code IS NULL) = (attempt = 1))"
            " OR (purged_at IS NOT NULL AND output IS NULL AND code IS NULL)",
            name="texts_or_purged",
        ),
        Index("ix_sandbox_executions_review_run_id_id", "review_run_id", "id"),
        # What the clean-up still has to purge.
        Index(
            "ix_sandbox_executions_with_text",
            "created_at",
            postgresql_where=text("output IS NOT NULL OR code IS NOT NULL"),
        ),
        # What a crash left behind.
        Index(
            "ix_sandbox_executions_open",
            "created_at",
            postgresql_where=text("outcome = 'started'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    review_run_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("review_runs.id", ondelete="CASCADE")
    )
    generated_test_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("generated_tests.id", ondelete="CASCADE")
    )
    attempt: Mapped[int] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(String(32))
    # A ``SandboxReason``.
    reason: Mapped[str | None] = mapped_column(String(32))
    # A ``SandboxLimit``: of its container, or of the one that fetched the packages.
    limit_hit: Mapped[str | None] = mapped_column(String(16))
    # From before the container is made until it is removed. None: there was none.
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    # The same for the packages. One container for all tests, so on all first attempts.
    install_ms: Mapped[int | None] = mapped_column(Integer)
    # Of the test that ran, and of all files of the repository that it could see.
    code_sha256: Mapped[str] = mapped_column(String(64))
    source_sha256: Mapped[str | None] = mapped_column(String(64))
    output_sha256: Mapped[str | None] = mapped_column(String(64))
    output: Mapped[str | None] = mapped_column(Text)
    code: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
