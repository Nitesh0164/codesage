"""repositories: reviews need an open consent; an ended consent switches them off

Revision: 0008
Follows: 0007

Two rules about ``repositories.reviews_enabled``, kept by the database
itself, whatever the code does (as ``removed_has_nothing_enabled`` is):

1. The switch cannot be turned ON for a repository that has no unrevoked
   consent given under its present installation
   (trigger ``repositories_reviews_need_consent``).
2. When a consent is revoked, for whatever reason, the switch of its
   repository goes OFF in the same statement, so in the same transaction
   (trigger ``repo_consents_revocation_disables_reviews``). A later
   consent does not turn it back on: that takes a person.

The triggers cannot know which consent TEXT is the current one (that is a
setting, not data). So "there is an unrevoked consent row" is the most the
database can demand; whether reviews may actually run is asked through
``app.repositories.reviews``, which also checks the version.

Also new: ``reviews_disabled_at``, the last time an administrator switched
the reviews off. A request to switch them on that was verified with GitHub
BEFORE that moment is refused when it arrives after it.

Before the triggers exist, every switch that is on without such a consent
is turned off. On a database that followed the rules so far this changes
nothing: no code ever turned the switch on.

Downgrade removes both triggers and the column. The switches keep their
values.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | None = None
depends_on: str | None = None

_OFF_WITHOUT_CONSENT = """
UPDATE repositories
   SET reviews_enabled = false
 WHERE reviews_enabled
   AND NOT EXISTS (
       SELECT 1
         FROM repo_consents c
        WHERE c.repository_id = repositories.id
          AND c.installation_id = repositories.installation_id
          AND c.revoked_at IS NULL
   )
"""

# 23514 = check_violation: the same class of error as a check constraint.
_NEED_CONSENT = """
CREATE FUNCTION repositories_reviews_need_consent() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.reviews_enabled AND (
        TG_OP = 'INSERT'
        OR NOT OLD.reviews_enabled
        OR NEW.installation_id IS DISTINCT FROM OLD.installation_id
    ) THEN
        IF NOT EXISTS (
            SELECT 1
              FROM repo_consents c
             WHERE c.repository_id = NEW.id
               AND c.installation_id = NEW.installation_id
               AND c.revoked_at IS NULL
        ) THEN
            RAISE EXCEPTION 'repositories: reviews need an open consent'
                USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$
"""

_NEED_CONSENT_TRIGGER = """
CREATE TRIGGER repositories_reviews_need_consent
BEFORE INSERT OR UPDATE ON repositories
FOR EACH ROW EXECUTE FUNCTION repositories_reviews_need_consent()
"""

_DISABLE = """
CREATE FUNCTION repo_consents_revocation_disables_reviews() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE repositories
       SET reviews_enabled = false, updated_at = now()
     WHERE id = NEW.repository_id
       AND reviews_enabled;
    RETURN NULL;
END;
$$
"""

_DISABLE_TRIGGER = """
CREATE TRIGGER repo_consents_revocation_disables_reviews
AFTER UPDATE ON repo_consents
FOR EACH ROW
WHEN (OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL)
EXECUTE FUNCTION repo_consents_revocation_disables_reviews()
"""


def upgrade() -> None:
    op.add_column(
        "repositories",
        sa.Column("reviews_disabled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(_OFF_WITHOUT_CONSENT)
    op.execute(_NEED_CONSENT)
    op.execute(_NEED_CONSENT_TRIGGER)
    op.execute(_DISABLE)
    op.execute(_DISABLE_TRIGGER)


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER repo_consents_revocation_disables_reviews ON repo_consents"
    )
    op.execute("DROP FUNCTION repo_consents_revocation_disables_reviews()")
    op.execute("DROP TRIGGER repositories_reviews_need_consent ON repositories")
    op.execute("DROP FUNCTION repositories_reviews_need_consent()")
    op.drop_column("repositories", "reviews_disabled_at")
