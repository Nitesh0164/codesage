"""webhook_deliveries

Revision: 0002
Follows: 0001

The durable record of every accepted webhook delivery. Written by hand; a
test compares the result with the models.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | None = None
depends_on: str | None = None

_TIMESTAMP = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "webhook_deliveries",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("delivery_id", sa.String(64), nullable=False),
        sa.Column("event", sa.String(64), nullable=False),
        sa.Column("action", sa.String(64), nullable=True),
        sa.Column("github_installation_id", sa.BigInteger, nullable=True),
        sa.Column("github_repository_id", sa.BigInteger, nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("result", sa.String(32), nullable=True),
        sa.Column("attempts", sa.Integer, server_default=sa.text("0"), nullable=False),
        sa.Column("error_type", sa.String(100), nullable=True),
        # The request body. Present only while the delivery waits.
        sa.Column("payload", sa.LargeBinary, nullable=True),
        sa.Column("payload_sha256", sa.String(64), nullable=False),
        sa.Column("body_bytes", sa.Integer, nullable=False),
        sa.Column(
            "conflict_count", sa.Integer, server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "requeue_count", sa.Integer, server_default=sa.text("0"), nullable=False
        ),
        sa.Column("received_at", _TIMESTAMP, nullable=False),
        sa.Column("expires_at", _TIMESTAMP, nullable=False),
        sa.Column("last_attempt_at", _TIMESTAMP, nullable=True),
        sa.Column("next_attempt_at", _TIMESTAMP, nullable=True),
        sa.Column("finished_at", _TIMESTAMP, nullable=True),
        sa.Column(
            "created_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_webhook_deliveries")),
        sa.UniqueConstraint(
            "delivery_id", name=op.f("uq_webhook_deliveries_delivery_id")
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'processed', 'dead')",
            name=op.f("ck_webhook_deliveries_status_known"),
        ),
        sa.CheckConstraint(
            "(status = 'queued') = (payload IS NOT NULL)",
            name=op.f("ck_webhook_deliveries_payload_only_while_queued"),
        ),
        sa.CheckConstraint(
            "(status = 'queued') = (next_attempt_at IS NOT NULL)",
            name=op.f("ck_webhook_deliveries_due_time_only_while_queued"),
        ),
        sa.CheckConstraint(
            "(status = 'queued') = (finished_at IS NULL)",
            name=op.f("ck_webhook_deliveries_finished_unless_queued"),
        ),
        sa.CheckConstraint(
            "attempts >= 0", name=op.f("ck_webhook_deliveries_attempts_not_negative")
        ),
        sa.CheckConstraint(
            "char_length(payload_sha256) = 64",
            name=op.f("ck_webhook_deliveries_payload_sha256_length"),
        ),
    )
    # Partial index: only the waiting rows, for the worker's sweep.
    op.create_index(
        "ix_webhook_deliveries_due",
        "webhook_deliveries",
        ["next_attempt_at"],
        postgresql_where=sa.text("status = 'queued'"),
    )


def downgrade() -> None:
    op.drop_index("ix_webhook_deliveries_due", table_name="webhook_deliveries")
    op.drop_table("webhook_deliveries")
