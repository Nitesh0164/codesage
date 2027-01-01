"""states of a real review run, the quota notice, and the usage ledger

Revision: 0013
Follows: 0012

1. ``review_runs`` may have the states ``quota_blocked`` and those of a real
   review. Nothing creates the latter before Phase 5.
2. ``review_runs.notice_claimed_at``: whether the comment about a used-up quota
   was claimed.
3. The authorization snapshot of the event, on the run. A trigger keeps it, and
   whose run it is, as it was written.
4. ``usage_ledger``: one row per call to a language model. Ids, numbers and fixed
   words; the money stays in ``budget_reservations``.

Downgrade is refused while the ledger has a row (it is the record of what was
sent) or a run has one of the new states (the old table could not hold it).
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | None = None
depends_on: str | None = None

_TIMESTAMP = sa.DateTime(timezone=True)
_STATUS = "ck_review_runs_status_known"
_OLD = "status IN ('skipped_no_consent', 'skipped_reviews_off')"
_NEW = (
    "status IN ('skipped_no_consent', 'skipped_reviews_off', "
    "'quota_blocked', 'queued', 'running', 'completed', 'failed', "
    "'superseded')"
)


_FIXED = """
CREATE FUNCTION review_runs_origin_is_fixed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'review_runs: where a run comes from is final'
        USING ERRCODE = '23514';
END;
$$
"""

_FIXED_TRIGGER = """
CREATE TRIGGER review_runs_origin_is_fixed
BEFORE UPDATE ON review_runs
FOR EACH ROW
WHEN (
    (OLD.repository_id, OLD.installation_id, OLD.delivery_id,
     OLD.pull_request_number, OLD.event_received_at, OLD.authorized_consent_id,
     OLD.authorized_switch_on_number)
    IS DISTINCT FROM
    (NEW.repository_id, NEW.installation_id, NEW.delivery_id,
     NEW.pull_request_number, NEW.event_received_at, NEW.authorized_consent_id,
     NEW.authorized_switch_on_number)
)
EXECUTE FUNCTION review_runs_origin_is_fixed()
"""

_REFUSE_DOWNGRADE = """
DO $$
BEGIN
    LOCK TABLE usage_ledger, review_runs IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM usage_ledger)
        OR EXISTS (
            SELECT 1 FROM review_runs
            WHERE status NOT IN ('skipped_no_consent', 'skipped_reviews_off')
        )
    THEN
        RAISE EXCEPTION 'there are calls or reviews on record: 0013 has to stay'
            USING ERRCODE = 'restrict_violation';
    END IF;
END
$$
"""


def _set_states(condition: str) -> None:
    op.drop_constraint(op.f(_STATUS), "review_runs")
    op.create_check_constraint(op.f(_STATUS), "review_runs", condition)


def upgrade() -> None:
    _set_states(_NEW)
    op.add_column(
        "review_runs", sa.Column("notice_claimed_at", _TIMESTAMP, nullable=True)
    )
    op.add_column(
        "review_runs", sa.Column("authorized_consent_id", sa.BigInteger, nullable=True)
    )
    op.add_column(
        "review_runs",
        sa.Column("authorized_switch_on_number", sa.Integer, nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_review_runs_a_review_was_authorized"),
        "review_runs",
        "status IN ('skipped_no_consent', 'skipped_reviews_off')"
        " OR (authorized_consent_id IS NOT NULL"
        " AND authorized_switch_on_number IS NOT NULL)",
    )
    op.create_index(
        "ix_review_runs_installation_id_created_at",
        "review_runs",
        ["installation_id", "created_at"],
    )
    op.execute(_FIXED)
    op.execute(_FIXED_TRIGGER)
    op.create_table(
        "usage_ledger",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("reservation_id", sa.BigInteger, nullable=True),
        # Not foreign keys: the record stays when a repository goes.
        sa.Column("repository_id", sa.BigInteger, nullable=False),
        sa.Column("review_run_id", sa.BigInteger, nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("task", sa.String(16), nullable=False),
        sa.Column("reasoning_effort", sa.String(16), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("http_status", sa.Integer, nullable=True),
        sa.Column("duration_ms", sa.Integer, nullable=False),
        sa.Column(
            "created_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_usage_ledger")),
        sa.ForeignKeyConstraint(
            ["reservation_id"],
            ["budget_reservations.id"],
            name=op.f("fk_usage_ledger_reservation_id_budget_reservations"),
        ),
        sa.UniqueConstraint(
            "reservation_id", name=op.f("uq_usage_ledger_reservation_id")
        ),
        sa.CheckConstraint(
            "(provider = 'openai' AND reservation_id IS NOT NULL)"
            " OR (provider = 'fake' AND reservation_id IS NULL)",
            name=op.f("ck_usage_ledger_real_calls_have_a_reservation"),
        ),
        sa.CheckConstraint(
            "task IN ('review', 'tests')", name=op.f("ck_usage_ledger_task_known")
        ),
        sa.CheckConstraint(
            "outcome IN ('answered', 'truncated', 'http_error', 'timeout', "
            "'connection_lost', 'never_connected', 'unusable')",
            name=op.f("ck_usage_ledger_outcome_known"),
        ),
        sa.CheckConstraint(
            "(outcome = 'http_error' AND http_status IS NOT NULL"
            " AND http_status BETWEEN 100 AND 599)"
            " OR (outcome <> 'http_error' AND http_status IS NULL)",
            name=op.f("ck_usage_ledger_http_status_when_error"),
        ),
        sa.CheckConstraint(
            "duration_ms >= 0", name=op.f("ck_usage_ledger_duration_not_negative")
        ),
    )
    # What a run has used is asked before every call.
    op.create_index(
        "ix_budget_reservations_review_run_id", "budget_reservations", ["review_run_id"]
    )
    op.create_index("ix_usage_ledger_review_run_id", "usage_ledger", ["review_run_id"])
    op.create_index(
        "ix_usage_ledger_repository_id_id", "usage_ledger", ["repository_id", "id"]
    )


def downgrade() -> None:
    op.execute(_REFUSE_DOWNGRADE)
    op.drop_index(
        "ix_budget_reservations_review_run_id", table_name="budget_reservations"
    )
    op.drop_table("usage_ledger")
    op.drop_index("ix_review_runs_installation_id_created_at", table_name="review_runs")
    op.execute("DROP TRIGGER review_runs_origin_is_fixed ON review_runs")
    op.execute("DROP FUNCTION review_runs_origin_is_fixed()")
    op.drop_constraint(op.f("ck_review_runs_a_review_was_authorized"), "review_runs")
    for name in (
        "authorized_switch_on_number",
        "authorized_consent_id",
        "notice_claimed_at",
    ):
        op.drop_column("review_runs", name)
    _set_states(_OLD)
