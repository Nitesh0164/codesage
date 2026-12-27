"""repo_access and the access-sync times of users

Revision: 0004
Follows: 0003

Which user may see which repository (a copy of what GitHub says), and three
times on ``users`` that say how fresh that copy is. Written by hand; a test
compares the result with the models.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | None = None
depends_on: str | None = None

_TIMESTAMP = sa.DateTime(timezone=True)


def upgrade() -> None:
    # All three start as NULL: nobody has been synced yet, so nobody has
    # access until their first complete sync.
    op.add_column("users", sa.Column("access_synced_at", _TIMESTAMP, nullable=True))
    op.add_column(
        "users", sa.Column("access_sync_requested_at", _TIMESTAMP, nullable=True)
    )
    op.add_column("users", sa.Column("access_sync_retry_at", _TIMESTAMP, nullable=True))

    op.create_table(
        "repo_access",
        sa.Column("user_id", sa.BigInteger, nullable=False),
        sa.Column("repository_id", sa.BigInteger, nullable=False),
        sa.Column("installation_id", sa.BigInteger, nullable=False),
        sa.Column("permission", sa.String(16), nullable=False),
        sa.Column("synced_at", _TIMESTAMP, nullable=False),
        sa.PrimaryKeyConstraint(
            "user_id", "repository_id", name=op.f("pk_repo_access")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_repo_access_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_repo_access_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["installation_id"],
            ["installations.id"],
            name=op.f("fk_repo_access_installation_id_installations"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "permission IN ('read', 'triage', 'write', 'maintain', 'admin')",
            name=op.f("ck_repo_access_permission_known"),
        ),
    )
    op.create_index(
        op.f("ix_repo_access_repository_id"), "repo_access", ["repository_id"]
    )
    op.create_index(
        op.f("ix_repo_access_installation_id"), "repo_access", ["installation_id"]
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_repo_access_installation_id"), table_name="repo_access")
    op.drop_index(op.f("ix_repo_access_repository_id"), table_name="repo_access")
    op.drop_table("repo_access")
    op.drop_column("users", "access_sync_retry_at")
    op.drop_column("users", "access_sync_requested_at")
    op.drop_column("users", "access_synced_at")
