"""what was authorized when an event arrived; consent texts only move forward

Revision: 0010
Follows: 0009

Four things that together answer "was this event covered when it arrived,
and is it still?" without comparing any clocks.

1. ``consent_text_activations``: which consent text is in force. A version
   is put into force by a person, once, and only a HIGHER one can follow.
   The newest row is the current text. A process that is configured with
   any other version finds no consent at all, and the database refuses a
   consent for any other version, whatever code asks for it. ``v1`` is in
   force from the start.
2. ``repositories.reviews_switch_on_number``: how often the reviews of this
   repository were switched on. The database counts (trigger), so "off and
   on again" can never look like "was on all the time".
3. ``webhook_deliveries.authorized_consent_id`` and
   ``authorized_switch_on_number``: the snapshot. Written by the INSERT that
   records the delivery, never afterwards: a trigger refuses every change of
   them, of the time of first arrival, and of what the delivery is about.
4. ``repositories.agreements_void_until``: whatever was agreed for this
   repository up to that moment does not count, because GitHub told us that
   it was away, or the App suspended, in between. It is there also when there
   was nothing to end at that moment, so an answer from GitHub that is older
   than the event cannot become a consent after it.

Switches that are on already get the number 1. Deliveries that are waiting
while this migration runs have no snapshot; they are not covered.

Consents that the older code left open although their repository had been
added again since are ended here.

Downgrade removes all of it. The older code does not know the snapshot. It is
refused once a newer text than ``v1`` was activated: the next upgrade would
start at ``v1`` again, and consents for it would come back to life.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | None = None
depends_on: str | None = None

# 23514 = check_violation: the same class of error as a check constraint.
_FORWARD_ONLY = """
CREATE FUNCTION consent_text_activations_forward_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'consent_text_activations is append-only'
            USING ERRCODE = '23514';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM consent_text_activations a
         WHERE a.version_number > NEW.version_number
    ) THEN
        RAISE EXCEPTION 'consent_text_activations: only a newer text can follow'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$
"""

_FORWARD_ONLY_TRIGGER = """
CREATE TRIGGER consent_text_activations_forward_only
BEFORE INSERT OR UPDATE OR DELETE ON consent_text_activations
FOR EACH ROW EXECUTE FUNCTION consent_text_activations_forward_only()
"""

_CURRENT_TEXT = """
CREATE FUNCTION repo_consents_need_current_text() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    -- Waits for an activation under way, and makes the next one wait for us:
    -- it has to see this consent to end it.
    LOCK TABLE consent_text_activations IN ROW SHARE MODE;
    IF NEW.consent_text_version IS DISTINCT FROM (
        SELECT 'v' || max(a.version_number) FROM consent_text_activations a
    ) THEN
        RAISE EXCEPTION 'repo_consents: not the consent text in force'
            USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;
$$
"""

_CURRENT_TEXT_TRIGGER = """
CREATE TRIGGER repo_consents_need_current_text
AFTER INSERT ON repo_consents
FOR EACH ROW EXECUTE FUNCTION repo_consents_need_current_text()
"""

_COUNT = """
CREATE FUNCTION repositories_count_switch_on() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.reviews_switch_on_number := NEW.reviews_enabled::integer;
    ELSIF NEW.reviews_enabled AND NOT OLD.reviews_enabled THEN
        NEW.reviews_switch_on_number := OLD.reviews_switch_on_number + 1;
    ELSE
        NEW.reviews_switch_on_number := OLD.reviews_switch_on_number;
    END IF;
    RETURN NEW;
END;
$$
"""

_COUNT_TRIGGER = """
CREATE TRIGGER repositories_count_switch_on
BEFORE INSERT OR UPDATE ON repositories
FOR EACH ROW EXECUTE FUNCTION repositories_count_switch_on()
"""

_FIXED = """
CREATE FUNCTION webhook_deliveries_receipt_is_fixed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'webhook_deliveries: what was recorded at receipt is final'
        USING ERRCODE = '23514';
END;
$$
"""

_FIXED_TRIGGER = """
CREATE TRIGGER webhook_deliveries_receipt_is_fixed
BEFORE UPDATE ON webhook_deliveries
FOR EACH ROW
WHEN (
    OLD.received_at IS DISTINCT FROM NEW.received_at
    OR OLD.authorized_consent_id IS DISTINCT FROM NEW.authorized_consent_id
    OR OLD.authorized_switch_on_number
        IS DISTINCT FROM NEW.authorized_switch_on_number
    OR (OLD.delivery_id, OLD.event, OLD.action, OLD.github_installation_id,
        OLD.github_repository_id, OLD.payload_sha256)
        IS DISTINCT FROM
       (NEW.delivery_id, NEW.event, NEW.action, NEW.github_installation_id,
        NEW.github_repository_id, NEW.payload_sha256)
)
EXECUTE FUNCTION webhook_deliveries_receipt_is_fixed()
"""

_END_WHAT_WAS_LEFT_OPEN = """
UPDATE repo_consents c
   SET revoked_at = greatest(now(), c.granted_at),
       revoke_reason = 'repository_removed'
  FROM repositories r
 WHERE r.id = c.repository_id
   AND c.revoked_at IS NULL
   AND c.granted_at <= r.agreements_void_until
"""

_REFUSE_DOWNGRADE = """
DO $$
BEGIN
    IF (SELECT max(version_number) FROM consent_text_activations) > 1 THEN
        RAISE EXCEPTION 'a newer consent text is in force: 0010 has to stay'
            USING ERRCODE = '23514';
    END IF;
END;
$$
"""


def upgrade() -> None:
    op.create_table(
        "consent_text_activations",
        sa.Column("version_number", sa.Integer, autoincrement=False, nullable=False),
        sa.Column(
            "activated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "version_number", name=op.f("pk_consent_text_activations")
        ),
        sa.CheckConstraint(
            "version_number BETWEEN 1 AND 9999",
            name=op.f("ck_consent_text_activations_version_number_range"),
        ),
    )
    op.execute("INSERT INTO consent_text_activations (version_number) VALUES (1)")
    op.execute(_FORWARD_ONLY)
    op.execute(_FORWARD_ONLY_TRIGGER)
    op.execute(_CURRENT_TEXT)
    op.execute(_CURRENT_TEXT_TRIGGER)

    op.add_column(
        "repositories",
        sa.Column(
            "reviews_switch_on_number",
            sa.Integer,
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.execute(
        "UPDATE repositories SET reviews_switch_on_number = 1 WHERE reviews_enabled"
    )
    op.execute(_COUNT)
    op.execute(_COUNT_TRIGGER)

    op.add_column(
        "repositories",
        sa.Column("agreements_void_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute("UPDATE repositories SET agreements_void_until = access_received_at")
    # The trigger of 0008 switches the reviews of these repositories off.
    op.execute(_END_WHAT_WAS_LEFT_OPEN)

    op.add_column(
        "webhook_deliveries",
        sa.Column("authorized_consent_id", sa.BigInteger, nullable=True),
    )
    op.add_column(
        "webhook_deliveries",
        sa.Column("authorized_switch_on_number", sa.Integer, nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_webhook_deliveries_no_switch_without_consent"),
        "webhook_deliveries",
        "authorized_switch_on_number IS NULL OR authorized_consent_id IS NOT NULL",
    )
    op.execute(_FIXED)
    op.execute(_FIXED_TRIGGER)


def downgrade() -> None:
    op.execute(_REFUSE_DOWNGRADE)
    op.execute("DROP TRIGGER webhook_deliveries_receipt_is_fixed ON webhook_deliveries")
    op.execute("DROP FUNCTION webhook_deliveries_receipt_is_fixed()")
    op.drop_constraint(
        op.f("ck_webhook_deliveries_no_switch_without_consent"), "webhook_deliveries"
    )
    op.drop_column("webhook_deliveries", "authorized_switch_on_number")
    op.drop_column("webhook_deliveries", "authorized_consent_id")

    op.execute("DROP TRIGGER repositories_count_switch_on ON repositories")
    op.execute("DROP FUNCTION repositories_count_switch_on()")
    op.drop_column("repositories", "reviews_switch_on_number")
    op.drop_column("repositories", "agreements_void_until")

    op.execute("DROP TRIGGER repo_consents_need_current_text ON repo_consents")
    op.execute("DROP FUNCTION repo_consents_need_current_text()")
    op.drop_table("consent_text_activations")
    op.execute("DROP FUNCTION consent_text_activations_forward_only()")
