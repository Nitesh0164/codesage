"""what a review found, and what the model looked at

Revision: 0015
Follows: 0014

1. ``findings``: one row per finding of a run. Four columns may quote the repository;
   they are purged after 30 days, and a check lets no row be purged in part.
2. ``tool_calls``: one row per tool the model had run. Places and hashes, no content.
3. ``review_runs``: how many files were reviewed, and how many were left out.

The new rows go with their run. Downgrade is refused while there are findings: a pull
request may have comments that only these rows explain.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | None = None
depends_on: str | None = None

_TIMESTAMP = sa.DateTime(timezone=True)

_FINDINGS = {
    "lines_in_order": "line > 0 AND end_line >= line",
    "severity_known": "severity IN ('critical', 'high', 'medium', 'low')",
    "category_known": (
        "category IN ('bug', 'security', 'performance', 'maintainability')"
    ),
    "source_known": "source IN ('model', 'ruff', 'bandit')",
    "confidence_in_range": "confidence BETWEEN 0 AND 1",
    "fingerprint_is_sha256": "fingerprint ~ '^[0-9a-f]{64}$'",
    "path_length": "char_length(path) BETWEEN 1 AND 1024",
    "rule_length": "char_length(rule) BETWEEN 1 AND 64",
    "title_length": "char_length(title) BETWEEN 1 AND 200",
    "message_length": "char_length(message) BETWEEN 1 AND 2000",
    "suggestion_length": "char_length(suggestion) <= 4000",
    "snippet_is_short": (
        "char_length(snippet) <= 2000 AND regexp_count(snippet, '\\r\\n|\\r|\\n') < 5"
    ),
    "purged_as_a_whole": (
        "(code_purged_at IS NULL AND title IS NOT NULL AND message IS NOT NULL)"
        " OR (code_purged_at IS NOT NULL AND title IS NULL AND message IS NULL"
        " AND suggestion IS NULL AND snippet IS NULL)"
    ),
}
_TOOL_CALLS = {
    "step_positive": "step > 0",
    "tool_known": (
        "tool IN ('get_diff', 'read_file', 'search_repo', 'run_linter', "
        "'run_security_scan', 'unknown')"
    ),
    "outcome_known": "outcome IN ('ok', 'refused', 'failed', 'timed_out')",
    "unknown_ran": "tool <> 'unknown' OR outcome = 'refused'",
    "refused_says_nothing": (
        "outcome <> 'refused' OR (path IS NULL AND line_start IS NULL)"
    ),
    "path_length": "char_length(path) BETWEEN 1 AND 1024",
    "lines_of_a_file": (
        "(line_start IS NULL AND line_end IS NULL)"
        " OR (path IS NOT NULL AND line_start IS NOT NULL AND line_end IS NOT NULL"
        " AND line_start > 0 AND line_end >= line_start)"
    ),
    "result_when_ok": "(result_sha256 IS NOT NULL) = (outcome = 'ok')",
    "result_is_sha256": "result_sha256 ~ '^[0-9a-f]{64}$'",
    "duration_not_negative": "duration_ms >= 0",
}

_FILES = "ck_review_runs_files_counted_together"

_REFUSE_DOWNGRADE = """
DO $$
BEGIN
    LOCK TABLE findings IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM findings) THEN
        RAISE EXCEPTION 'there are findings: 0015 has to stay'
            USING ERRCODE = 'restrict_violation';
    END IF;
END
$$
"""


def _create(table: str, checks: dict[str, str], *columns: sa.Column[object]) -> None:
    op.create_table(
        table,
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("review_run_id", sa.BigInteger, nullable=False),
        *columns,
        sa.Column(
            "created_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}")),
        sa.ForeignKeyConstraint(
            ["review_run_id"],
            ["review_runs.id"],
            name=op.f(f"fk_{table}_review_run_id_review_runs"),
            ondelete="CASCADE",
        ),
        *(
            sa.CheckConstraint(condition, name=op.f(f"ck_{table}_{name}"))
            for name, condition in checks.items()
        ),
    )
    op.create_index(f"ix_{table}_review_run_id_id", table, ["review_run_id", "id"])


def upgrade() -> None:
    _create(
        "findings",
        _FINDINGS,
        sa.Column("path", sa.Text, nullable=False),
        sa.Column("line", sa.Integer, nullable=False),
        sa.Column("end_line", sa.Integer, nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("category", sa.String(16), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("confidence", sa.Double, nullable=False),
        sa.Column("rule", sa.Text, nullable=True),
        sa.Column("title", sa.Text, nullable=True),
        sa.Column("message", sa.Text, nullable=True),
        sa.Column("suggestion", sa.Text, nullable=True),
        sa.Column("snippet", sa.Text, nullable=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("code_purged_at", _TIMESTAMP, nullable=True),
    )
    op.create_index(
        "ix_findings_with_code",
        "findings",
        ["created_at"],
        postgresql_where=sa.text("code_purged_at IS NULL"),
    )
    _create(
        "tool_calls",
        _TOOL_CALLS,
        sa.Column("step", sa.Integer, nullable=False),
        sa.Column("tool", sa.String(32), nullable=False),
        sa.Column("path", sa.Text, nullable=True),
        sa.Column("line_start", sa.Integer, nullable=True),
        sa.Column("line_end", sa.Integer, nullable=True),
        sa.Column("result_sha256", sa.String(64), nullable=True),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("duration_ms", sa.Integer, nullable=False),
    )
    for name in ("files_reviewed", "files_left_out"):
        op.add_column("review_runs", sa.Column(name, sa.Integer, nullable=True))
    op.create_check_constraint(
        op.f(_FILES),
        "review_runs",
        "(files_reviewed IS NULL AND files_left_out IS NULL)"
        " OR (files_reviewed IS NOT NULL AND files_left_out IS NOT NULL"
        " AND files_reviewed >= 0 AND files_left_out >= 0)",
    )


def downgrade() -> None:
    op.execute(_REFUSE_DOWNGRADE)
    op.drop_constraint(op.f(_FILES), "review_runs")
    for name in ("files_left_out", "files_reviewed"):
        op.drop_column("review_runs", name)
    op.drop_table("tool_calls")
    op.drop_table("findings")
