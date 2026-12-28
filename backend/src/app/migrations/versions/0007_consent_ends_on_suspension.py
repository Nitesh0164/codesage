"""repo_consents: a suspension ends a consent too

Revision: 0007
Follows: 0006

One more reason a consent can end: ``installation_suspended``. The list of
reasons is a check constraint, so the constraint is replaced.

Why a new migration and not an edit of 0006: a migration that may already
have been applied to a database is never changed. A database at 0006
would keep the old list and nobody would notice until the first
suspension failed.

Downgrade puts the old list back. It fails, on purpose, while a row holds
the new reason: a consent record is not rewritten to fit an older schema.
"""

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | None = None
depends_on: str | None = None

_NAME = "ck_repo_consents_revoke_reason_known"

_BEFORE = (
    "revoke_reason IN ('user', 'superseded', 'repository_removed', "
    "'repository_moved', 'installation_ended')"
)
_AFTER = (
    "revoke_reason IN ('user', 'superseded', 'repository_removed', "
    "'repository_moved', 'installation_ended', 'installation_suspended')"
)


def upgrade() -> None:
    op.drop_constraint(op.f(_NAME), "repo_consents", type_="check")
    op.create_check_constraint(op.f(_NAME), "repo_consents", _AFTER)


def downgrade() -> None:
    op.drop_constraint(op.f(_NAME), "repo_consents", type_="check")
    op.create_check_constraint(op.f(_NAME), "repo_consents", _BEFORE)
