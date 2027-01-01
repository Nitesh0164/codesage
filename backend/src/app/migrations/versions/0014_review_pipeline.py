"""how far a review has come, and the pull requests

Revision: 0014
Follows: 0013

1. ``review_runs``: the commits that were reviewed, when it started and ended, why
   it ended without a review, and the state ``not_reviewed``.
2. A trigger: a run only goes forward. An ended run stays ended, and the commits
   it is about are written once.
3. ``pull_requests``: one row per pull request that was looked at. Numbers and
   hashes; no title, no author, no branch.

Downgrade is refused while a run has ended as ``not_reviewed`` (the old table could
not hold it).
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | None = None
depends_on: str | None = None

_TIMESTAMP = sa.DateTime(timezone=True)
_STATUS = "ck_review_runs_status_known"
_OLD = (
    "status IN ('skipped_no_consent', 'skipped_reviews_off', "
    "'quota_blocked', 'queued', 'running', 'completed', 'failed', "
    "'superseded')"
)
_NEW = (
    "status IN ('skipped_no_consent', 'skipped_reviews_off', "
    "'quota_blocked', 'queued', 'running', 'completed', 'failed', "
    "'superseded', 'not_reviewed')"
)

_FORWARD = """
CREATE FUNCTION review_runs_only_go_forward() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status <> OLD.status AND NOT (
        (OLD.status = 'queued' AND NEW.status IN
            ('running', 'failed', 'superseded', 'not_reviewed'))
        OR (OLD.status = 'running' AND NEW.status IN
            ('completed', 'failed', 'superseded', 'not_reviewed'))
    ) THEN
        RAISE EXCEPTION 'review_runs: a run only goes forward'
            USING ERRCODE = '23514';
    END IF;
    IF (OLD.head_sha IS NOT NULL AND NEW.head_sha IS DISTINCT FROM OLD.head_sha)
        OR (OLD.base_sha IS NOT NULL AND NEW.base_sha IS DISTINCT FROM OLD.base_sha)
    THEN
        RAISE EXCEPTION 'review_runs: the reviewed commits are final'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$
"""

_FORWARD_TRIGGER = """
CREATE TRIGGER review_runs_only_go_forward
BEFORE UPDATE ON review_runs
FOR EACH ROW EXECUTE FUNCTION review_runs_only_go_forward()
"""

_REFUSE_DOWNGRADE = """
DO $$
BEGIN
    LOCK TABLE review_runs IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM review_runs WHERE status = 'not_reviewed') THEN
        RAISE EXCEPTION 'there are runs the old table cannot hold: 0014 has to stay'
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
    for column in (
        sa.Column("head_sha", sa.String(64), nullable=True),
        sa.Column("base_sha", sa.String(64), nullable=True),
        sa.Column("started_at", _TIMESTAMP, nullable=True),
        sa.Column("finished_at", _TIMESTAMP, nullable=True),
        sa.Column("end_reason", sa.String(32), nullable=True),
    ):
        op.add_column("review_runs", column)
    op.create_check_constraint(
        op.f("ck_review_runs_no_review_has_a_reason"),
        "review_runs",
        "(end_reason IS NOT NULL) = (status IN ('failed', 'not_reviewed'))",
    )
    op.create_index(
        "ix_review_runs_repository_id_pull_request_number",
        "review_runs",
        ["repository_id", "pull_request_number"],
    )
    # The sweep asks for these every minute; they are always few.
    op.create_index(
        "ix_review_runs_open",
        "review_runs",
        ["id"],
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.execute(_FORWARD)
    op.execute(_FORWARD_TRIGGER)
    op.create_table(
        "pull_requests",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("repository_id", sa.BigInteger, nullable=False),
        sa.Column("installation_id", sa.BigInteger, nullable=False),
        sa.Column("number", sa.Integer, nullable=False),
        sa.Column("head_sha", sa.String(64), nullable=False),
        sa.Column("base_sha", sa.String(64), nullable=False),
        sa.Column(
            "created_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("updated_at", _TIMESTAMP, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pull_requests")),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_pull_requests_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["installation_id"],
            ["installations.id"],
            name=op.f("fk_pull_requests_installation_id_installations"),
            ondelete="CASCADE",
        ),
        # With the installation: after a transfer the new owner starts anew.
        sa.UniqueConstraint(
            "repository_id",
            "installation_id",
            "number",
            name=op.f("uq_pull_requests_repository_id"),
        ),
        sa.CheckConstraint("number > 0", name=op.f("ck_pull_requests_number_positive")),
    )


def downgrade() -> None:
    op.execute(_REFUSE_DOWNGRADE)
    op.drop_table("pull_requests")
    op.execute("DROP TRIGGER review_runs_only_go_forward ON review_runs")
    op.execute("DROP FUNCTION review_runs_only_go_forward()")
    op.drop_index("ix_review_runs_open", table_name="review_runs")
    op.drop_index(
        "ix_review_runs_repository_id_pull_request_number", table_name="review_runs"
    )
    op.drop_constraint(op.f("ck_review_runs_no_review_has_a_reason"), "review_runs")
    for name in ("end_reason", "finished_at", "started_at", "base_sha", "head_sha"):
        op.drop_column("review_runs", name)
    _set_states(_OLD)
