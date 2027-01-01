"""what the sandbox did with a generated test

Revision: 0018
Follows: 0017

``sandbox_executions``: one row for each attempt to run a test, written before the first
container starts. What pytest said and the repaired test are purged after 30 days; their
hashes and the rest of the row stay.

The rows go with their run and with their test. Downgrade is refused while there are
any: without them the same tests would be run again.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "sandbox_executions"
_TIMESTAMP = sa.DateTime(timezone=True)

_CHECKS = {
    "attempt_in_range": "attempt BETWEEN 1 AND 2",
    "outcome_known": (
        "outcome IN ('started', 'interrupted', 'repaired', 'kept', "
        "'regression_candidate', 'discarded')"
    ),
    "reason_known": (
        "reason IN ('passed', 'expectation_not_met', 'code_crashed', "
        "'test_broken', 'missing_in_sandbox', 'timed_out', 'out_of_memory', "
        "'odd_report', "
        "'packages_failed', 'not_runnable', 'not_repaired', 'not_allowed', "
        "'engine_failed', 'no_source')"
    ),
    "an_end_has_a_reason": "(reason IS NULL) = (outcome IN ('started', 'interrupted'))",
    "kept_has_passed": (
        "(outcome = 'kept') = (reason IS NOT NULL AND reason = 'passed')"
    ),
    "finished_or_started": "(finished_at IS NULL) = (outcome = 'started')",
    "repaired_once": "attempt = 1 OR outcome NOT IN ('started', 'repaired')",
    "a_candidate_has_evidence": (
        "outcome <> 'regression_candidate' OR output_sha256 IS NOT NULL"
    ),
    "limit_known": "limit_hit IN ('time', 'memory')",
    "durations_not_negative": "duration_ms >= 0 AND install_ms >= 0",
    "code_is_sha256": "code_sha256 ~ '^[0-9a-f]{64}$'",
    "source_is_sha256": "source_sha256 ~ '^[0-9a-f]{64}$'",
    "output_is_sha256": "output_sha256 ~ '^[0-9a-f]{64}$'",
    "output_length": "char_length(output) BETWEEN 1 AND 6000",
    "code_length": "char_length(code) BETWEEN 1 AND 40000",
    "texts_or_purged": (
        "(purged_at IS NULL AND (output IS NULL) = (output_sha256 IS NULL) AND "
        "(code IS NULL) = (attempt = 1)) OR (purged_at IS NOT NULL AND output IS "
        "NULL AND code IS NULL)"
    ),
}

_REFUSE_DOWNGRADE = """
DO $$
BEGIN
    LOCK TABLE sandbox_executions IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM sandbox_executions) THEN
        RAISE EXCEPTION 'there are executions: 0018 has to stay'
            USING ERRCODE = 'restrict_violation';
    END IF;
END
$$
"""


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("review_run_id", sa.BigInteger, nullable=False),
        sa.Column("generated_test_id", sa.BigInteger, nullable=False),
        sa.Column("attempt", sa.Integer, nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("reason", sa.String(32), nullable=True),
        sa.Column("limit_hit", sa.String(16), nullable=True),
        sa.Column("duration_ms", sa.Integer, nullable=True),
        sa.Column("install_ms", sa.Integer, nullable=True),
        sa.Column("code_sha256", sa.String(64), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=True),
        sa.Column("output_sha256", sa.String(64), nullable=True),
        sa.Column("output", sa.Text, nullable=True),
        sa.Column("code", sa.Text, nullable=True),
        sa.Column(
            "created_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("finished_at", _TIMESTAMP, nullable=True),
        sa.Column("purged_at", _TIMESTAMP, nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_TABLE}")),
        sa.UniqueConstraint(
            "generated_test_id",
            "attempt",
            name=op.f(f"uq_{_TABLE}_generated_test_id"),
        ),
        *(
            sa.ForeignKeyConstraint(
                [column],
                [f"{table}.id"],
                name=op.f(f"fk_{_TABLE}_{column}_{table}"),
                ondelete="CASCADE",
            )
            for column, table in (
                ("review_run_id", "review_runs"),
                ("generated_test_id", "generated_tests"),
            )
        ),
        *(
            sa.CheckConstraint(condition, name=op.f(f"ck_{_TABLE}_{name}"))
            for name, condition in _CHECKS.items()
        ),
    )
    op.create_index(f"ix_{_TABLE}_review_run_id_id", _TABLE, ["review_run_id", "id"])
    op.create_index(
        f"ix_{_TABLE}_with_text",
        _TABLE,
        ["created_at"],
        postgresql_where=sa.text("output IS NOT NULL OR code IS NOT NULL"),
    )
    op.create_index(
        f"ix_{_TABLE}_open",
        _TABLE,
        ["created_at"],
        postgresql_where=sa.text("outcome = 'started'"),
    )


def downgrade() -> None:
    op.execute(_REFUSE_DOWNGRADE)
    op.drop_table(_TABLE)
