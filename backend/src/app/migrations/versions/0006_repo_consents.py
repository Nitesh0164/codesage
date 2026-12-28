"""repo_consents: who allowed AI reviews for a repository, and for which text

Revision: 0006
Follows: 0005

One table, one partial unique index and one trigger. The trigger makes a
consent a record: a row can be revoked once and can otherwise neither be
changed nor deleted, whoever sends the statement. Written by hand; a test
compares the result with the models.

The migration creates no rows: every repository starts without consent.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | None = None
depends_on: str | None = None

_TIMESTAMP = sa.DateTime(timezone=True)

# 23001 = restrict_violation: "this change is not allowed here".
#
# DELETE: never. UPDATE: only on a row that is not revoked yet, only if it
# revokes the row, and only if everything that says who agreed to what and
# when stays as it is.
_KEEP_RECORD = """
CREATE FUNCTION repo_consents_keep_record() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'repo_consents: a consent record is never deleted'
            USING ERRCODE = '23001';
    END IF;
    IF OLD.revoked_at IS NOT NULL THEN
        RAISE EXCEPTION 'repo_consents: a revoked consent cannot be changed'
            USING ERRCODE = '23001';
    END IF;
    IF NEW.revoked_at IS NULL
        OR NEW.id IS DISTINCT FROM OLD.id
        OR NEW.repository_id IS DISTINCT FROM OLD.repository_id
        OR NEW.installation_id IS DISTINCT FROM OLD.installation_id
        OR NEW.granted_by_user_id IS DISTINCT FROM OLD.granted_by_user_id
        OR NEW.granted_by_github_user_id
            IS DISTINCT FROM OLD.granted_by_github_user_id
        OR NEW.consent_text_version IS DISTINCT FROM OLD.consent_text_version
        OR NEW.granted_at IS DISTINCT FROM OLD.granted_at
    THEN
        RAISE EXCEPTION 'repo_consents: only a revocation can be recorded'
            USING ERRCODE = '23001';
    END IF;
    RETURN NEW;
END;
$$
"""

_RECORD_ONLY = """
CREATE TRIGGER repo_consents_record_only
BEFORE UPDATE OR DELETE ON repo_consents
FOR EACH ROW EXECUTE FUNCTION repo_consents_keep_record()
"""


def upgrade() -> None:
    op.create_table(
        "repo_consents",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("repository_id", sa.BigInteger, nullable=False),
        sa.Column("installation_id", sa.BigInteger, nullable=False),
        sa.Column("granted_by_user_id", sa.BigInteger, nullable=False),
        sa.Column("granted_by_github_user_id", sa.BigInteger, nullable=False),
        sa.Column("consent_text_version", sa.String(8), nullable=False),
        sa.Column("granted_at", _TIMESTAMP, nullable=False),
        sa.Column("revoked_at", _TIMESTAMP, nullable=True),
        sa.Column("revoked_by_user_id", sa.BigInteger, nullable=True),
        sa.Column("revoke_reason", sa.String(24), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_repo_consents")),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_repo_consents_repository_id_repositories"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["installation_id"],
            ["installations.id"],
            name=op.f("fk_repo_consents_installation_id_installations"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["granted_by_user_id"],
            ["users.id"],
            name=op.f("fk_repo_consents_granted_by_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["revoked_by_user_id"],
            ["users.id"],
            name=op.f("fk_repo_consents_revoked_by_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "consent_text_version ~ '^v[1-9][0-9]{0,3}$'",
            name=op.f("ck_repo_consents_version_looks_like_a_version"),
        ),
        sa.CheckConstraint(
            "revoke_reason IN ('user', 'superseded', 'repository_removed', "
            "'repository_moved', 'installation_ended')",
            name=op.f("ck_repo_consents_revoke_reason_known"),
        ),
        sa.CheckConstraint(
            "(revoked_at IS NULL) = (revoke_reason IS NULL)",
            name=op.f("ck_repo_consents_revocation_is_complete"),
        ),
        sa.CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= granted_at",
            name=op.f("ck_repo_consents_revoked_after_granted"),
        ),
        sa.CheckConstraint(
            "(revoked_by_user_id IS NOT NULL) = (revoke_reason IS NOT NULL "
            "AND revoke_reason = 'user')",
            name=op.f("ck_repo_consents_only_a_withdrawal_names_a_user"),
        ),
    )
    op.create_index(
        op.f("ix_repo_consents_repository_id"), "repo_consents", ["repository_id"]
    )
    op.create_index(
        op.f("ix_repo_consents_installation_id"), "repo_consents", ["installation_id"]
    )
    # At most one unrevoked consent per repository.
    op.create_index(
        "uq_repo_consents_unrevoked_repository",
        "repo_consents",
        ["repository_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.execute(_KEEP_RECORD)
    op.execute(_RECORD_ONLY)


def downgrade() -> None:
    op.execute("DROP TRIGGER repo_consents_record_only ON repo_consents")
    op.execute("DROP FUNCTION repo_consents_keep_record()")
    op.drop_index("uq_repo_consents_unrevoked_repository", table_name="repo_consents")
    op.drop_index(op.f("ix_repo_consents_installation_id"), table_name="repo_consents")
    op.drop_index(op.f("ix_repo_consents_repository_id"), table_name="repo_consents")
    op.drop_table("repo_consents")
