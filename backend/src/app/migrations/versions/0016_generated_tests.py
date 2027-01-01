"""the tests the model wrote

Revision: 0016
Follows: 0015

``generated_tests``: one row for each function of a run that a test was wanted for, with
the test or the reason why there is none. The code is purged after 30 days; its hash and
the rest of the row stay.

The rows go with their run. Downgrade is refused while there are any: a test that was
paid for cannot be made again.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "generated_tests"
_TIMESTAMP = sa.DateTime(timezone=True)

_CHECKS = {
    "path_length": "char_length(path) BETWEEN 1 AND 1024",
    "name_length": "char_length(name) BETWEEN 1 AND 201",
    "line_positive": "line > 0",
    "status_known": "status IN ('generated', 'not_generated')",
    "reason_known": (
        "reason IN ('no_room', 'no_answer', 'not_asked', 'simulated', 'unusable', "
        "'declined', 'rejected')"
    ),
    "no_test_has_a_reason": "(reason IS NOT NULL) = (status = 'not_generated')",
    "attempts_in_range": (
        "attempts BETWEEN 0 AND 2 AND (attempts > 0 OR status = 'not_generated')"
    ),
    "code_length": "char_length(code) BETWEEN 1 AND 40000",
    "code_is_sha256": "code_sha256 ~ '^[0-9a-f]{64}$'",
    "a_test_has_a_hash": "(code_sha256 IS NULL) = (status = 'not_generated')",
    "code_or_purged": (
        "(code_sha256 IS NULL AND code IS NULL AND code_purged_at IS NULL)"
        " OR (code_sha256 IS NOT NULL"
        " AND (code IS NULL) = (code_purged_at IS NOT NULL))"
    ),
}

_REFUSE_DOWNGRADE = """
DO $$
BEGIN
    LOCK TABLE generated_tests IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM generated_tests) THEN
        RAISE EXCEPTION 'there are generated tests: 0016 has to stay'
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
        sa.Column("path", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("line", sa.Integer, nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("reason", sa.String(32), nullable=True),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("code", sa.Text, nullable=True),
        sa.Column("code_sha256", sa.String(64), nullable=True),
        sa.Column(
            "created_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("code_purged_at", _TIMESTAMP, nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_TABLE}")),
        sa.ForeignKeyConstraint(
            ["review_run_id"],
            ["review_runs.id"],
            name=op.f(f"fk_{_TABLE}_review_run_id_review_runs"),
            ondelete="CASCADE",
        ),
        *(
            sa.CheckConstraint(condition, name=op.f(f"ck_{_TABLE}_{name}"))
            for name, condition in _CHECKS.items()
        ),
    )
    op.create_index(f"ix_{_TABLE}_review_run_id_id", _TABLE, ["review_run_id", "id"])
    op.create_index(
        f"ix_{_TABLE}_with_code",
        _TABLE,
        ["created_at"],
        postgresql_where=sa.text("code IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute(_REFUSE_DOWNGRADE)
    op.drop_table(_TABLE)
