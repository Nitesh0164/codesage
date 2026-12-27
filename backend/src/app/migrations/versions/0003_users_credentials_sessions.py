"""users, user_credentials, sessions

Revision: 0003
Follows: 0002

People who signed in with GitHub, their encrypted GitHub tokens and their
login sessions. Written by hand; a test compares the result with the models.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | None = None
depends_on: str | None = None

_TIMESTAMP = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("github_user_id", sa.BigInteger, nullable=False),
        sa.Column("github_login", sa.String(255), nullable=False),
        sa.Column("name", sa.String(255), nullable=True),
        sa.Column("avatar_url", sa.String(500), nullable=True),
        sa.Column("last_login_at", _TIMESTAMP, nullable=False),
        sa.Column(
            "created_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("github_user_id", name=op.f("uq_users_github_user_id")),
        sa.CheckConstraint(
            "github_user_id > 0", name=op.f("ck_users_github_user_id_positive")
        ),
    )

    op.create_table(
        "user_credentials",
        sa.Column("user_id", sa.BigInteger, nullable=False),
        # Fernet ciphertext, never a token.
        sa.Column("access_token_encrypted", sa.Text, nullable=False),
        sa.Column("access_token_expires_at", _TIMESTAMP, nullable=True),
        sa.Column("refresh_token_encrypted", sa.Text, nullable=True),
        sa.Column("refresh_token_expires_at", _TIMESTAMP, nullable=True),
        sa.Column(
            "created_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", _TIMESTAMP, server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_user_credentials")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_user_credentials_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "refresh_token_expires_at IS NULL OR refresh_token_encrypted IS NOT NULL",
            name=op.f("ck_user_credentials_refresh_expiry_needs_token"),
        ),
    )

    op.create_table(
        "sessions",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("user_id", sa.BigInteger, nullable=False),
        # SHA-256 of the session token. The token itself is never stored.
        sa.Column("token_sha256", sa.LargeBinary, nullable=False),
        sa.Column("created_at", _TIMESTAMP, nullable=False),
        sa.Column("last_seen_at", _TIMESTAMP, nullable=False),
        sa.Column("expires_at", _TIMESTAMP, nullable=False),
        sa.Column("revoked_at", _TIMESTAMP, nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sessions")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_sessions_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("token_sha256", name=op.f("uq_sessions_token_sha256")),
        sa.CheckConstraint(
            "octet_length(token_sha256) = 32",
            name=op.f("ck_sessions_token_sha256_length"),
        ),
        sa.CheckConstraint(
            "expires_at > created_at", name=op.f("ck_sessions_expires_after_creation")
        ),
        sa.CheckConstraint(
            "last_seen_at >= created_at", name=op.f("ck_sessions_seen_after_creation")
        ),
    )
    op.create_index(op.f("ix_sessions_user_id"), "sessions", ["user_id"])


def downgrade() -> None:
    # Children first: both point at users.
    op.drop_index(op.f("ix_sessions_user_id"), table_name="sessions")
    op.drop_table("sessions")
    op.drop_table("user_credentials")
    op.drop_table("users")
