"""review_runs: what became of a pull request event

Revision: 0009
Follows: 0008

One table and one index. Written by hand; a test compares the result with
the models.

Every run names the repository AND the installation it was recorded under:
a repository that is transferred keeps its row, and the new owner must not
see the runs of the former one.

The migration creates no rows. Downgrade removes the table and with it the
record of what was skipped; nothing else refers to it.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | None = None
depends_on: str | None = None

_TIMESTAMP = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "review_runs",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("repository_id", sa.BigInteger, nullable=False),
        sa.Column("installation_id", sa.BigInteger, nullable=False),
        # Not a foreign key: delivery records are deleted after 30 days.
        sa.Column("delivery_id", sa.String(64), nullable=False),
        sa.Column("pull_request_number", sa.Integer, nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("event_received_at", _TIMESTAMP, nullable=False),
        sa.Column(
            "created_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_review_runs")),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_review_runs_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["installation_id"],
            ["installations.id"],
            name=op.f("fk_review_runs_installation_id_installations"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("delivery_id", name=op.f("uq_review_runs_delivery_id")),
        sa.CheckConstraint(
            "status IN ('skipped_no_consent', 'skipped_reviews_off')",
            name=op.f("ck_review_runs_status_known"),
        ),
        sa.CheckConstraint(
            "pull_request_number > 0",
            name=op.f("ck_review_runs_pull_request_number_positive"),
        ),
    )
    op.create_index(
        "ix_review_runs_repository_id_installation_id_id",
        "review_runs",
        ["repository_id", "installation_id", "id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_review_runs_repository_id_installation_id_id", table_name="review_runs"
    )
    op.drop_table("review_runs")
