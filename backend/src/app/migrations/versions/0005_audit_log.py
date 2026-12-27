"""audit_log: what administrators did, append-only

Revision: 0005
Follows: 0004

One table and one trigger. The trigger makes "append-only" a rule of the
database: an UPDATE or DELETE of a row fails, whoever sends it. Written by
hand; a test compares the result with the models.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | None = None
depends_on: str | None = None

_TIMESTAMP = sa.DateTime(timezone=True)

# 23001 = restrict_violation: "this change is not allowed here".
_REFUSE_CHANGE = """
CREATE FUNCTION audit_log_refuse_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only' USING ERRCODE = '23001';
END;
$$
"""

_APPEND_ONLY = """
CREATE TRIGGER audit_log_append_only
BEFORE UPDATE OR DELETE ON audit_log
FOR EACH ROW EXECUTE FUNCTION audit_log_refuse_change()
"""


def upgrade() -> None:
    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("occurred_at", _TIMESTAMP, nullable=False),
        # No foreign keys: a record outlives what it points to.
        sa.Column("actor_user_id", sa.BigInteger, nullable=False),
        sa.Column("actor_github_user_id", sa.BigInteger, nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("method", sa.String(8), nullable=False),
        sa.Column("route", sa.String(200), nullable=False),
        sa.Column("target_type", sa.String(32), nullable=True),
        sa.Column("target_id", sa.BigInteger, nullable=True),
        sa.Column("request_id", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_log")),
        sa.CheckConstraint(
            r"action ~ '^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$'",
            name=op.f("ck_audit_log_action_is_a_fixed_name"),
        ),
        sa.CheckConstraint(
            "(target_type IS NULL) = (target_id IS NULL)",
            name=op.f("ck_audit_log_target_is_complete"),
        ),
    )
    op.create_index("ix_audit_log_actor_user_id", "audit_log", ["actor_user_id", "id"])
    op.execute(_REFUSE_CHANGE)
    op.execute(_APPEND_ONLY)


def downgrade() -> None:
    op.execute("DROP TRIGGER audit_log_append_only ON audit_log")
    op.execute("DROP FUNCTION audit_log_refuse_change()")
    op.drop_index("ix_audit_log_actor_user_id", table_name="audit_log")
    op.drop_table("audit_log")
