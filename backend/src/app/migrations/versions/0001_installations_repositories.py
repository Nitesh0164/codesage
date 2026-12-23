"""installations and repositories

Revision: 0001
Follows: nothing (the first migration)

Written by hand, not generated: every column and constraint is spelled out,
and a test compares the result with the models.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None

_TIMESTAMP = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "installations",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("github_installation_id", sa.BigInteger, nullable=False),
        sa.Column("account_id", sa.BigInteger, nullable=False),
        sa.Column("account_login", sa.String(255), nullable=False),
        sa.Column("account_type", sa.String(32), nullable=False),
        sa.Column("repository_selection", sa.String(16), nullable=False),
        sa.Column("github_updated_at", _TIMESTAMP, nullable=False),
        sa.Column("suspended_at", _TIMESTAMP, nullable=True),
        sa.Column("suspension_github_at", _TIMESTAMP, nullable=True),
        sa.Column("suspension_received_at", _TIMESTAMP, nullable=True),
        sa.Column("uninstalled_at", _TIMESTAMP, nullable=True),
        sa.Column(
            "created_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_installations")),
        sa.UniqueConstraint(
            "github_installation_id",
            name=op.f("uq_installations_github_installation_id"),
        ),
        sa.CheckConstraint(
            "repository_selection IN ('all', 'selected')",
            name=op.f("ck_installations_repository_selection_known"),
        ),
        sa.CheckConstraint(
            "(suspension_github_at IS NULL) = (suspension_received_at IS NULL)",
            name=op.f("ck_installations_suspension_clock_complete"),
        ),
    )
    op.create_table(
        "repositories",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("github_repository_id", sa.BigInteger, nullable=False),
        sa.Column("installation_id", sa.BigInteger, nullable=False),
        sa.Column("full_name", sa.String(300), nullable=False),
        sa.Column("private", sa.Boolean, nullable=False),
        # Both switches are OFF unless a later, explicit step turns them on.
        sa.Column(
            "reviews_enabled",
            sa.Boolean,
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "sandbox_approved",
            sa.Boolean,
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("removed_at", _TIMESTAMP, nullable=True),
        sa.Column("access_github_at", _TIMESTAMP, nullable=False),
        sa.Column("access_received_at", _TIMESTAMP, nullable=False),
        sa.Column(
            "created_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_repositories")),
        sa.UniqueConstraint(
            "github_repository_id",
            name=op.f("uq_repositories_github_repository_id"),
        ),
        sa.ForeignKeyConstraint(
            ["installation_id"],
            ["installations.id"],
            name=op.f("fk_repositories_installation_id_installations"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "removed_at IS NULL OR (NOT reviews_enabled AND NOT sandbox_approved)",
            name=op.f("ck_repositories_removed_has_nothing_enabled"),
        ),
    )
    op.create_index(
        op.f("ix_repositories_installation_id"), "repositories", ["installation_id"]
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_repositories_installation_id"), table_name="repositories")
    op.drop_table("repositories")
    op.drop_table("installations")
