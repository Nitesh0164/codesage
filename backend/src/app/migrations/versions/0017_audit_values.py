"""audit_log: what a value was, and what it became; a new overrun is a new stop

Revision: 0017
Follows: 0016

``old_value`` and ``new_value``, for the changes an administrator makes. Both or
neither: rows from before have none, and neither has the row of a request.

The database takes the fixed forms only (on or off, an amount of money, a quota "day/
month"): no name and no text fits. The trigger of ``0005`` refuses every change of a
row, so it covers the new columns as it is.

``budget_reservations_overrun`` (``0012``): a call that cost more than was reserved
stops everything. If a stop was on already, that one kept its time and reason, and
nobody saw the overrun: an administrator lifts the stop that was SHOWN, by its time, and
so lifted both. Now the overrun gets a time of its own and is the reason. Downgrade puts
the function of ``0012`` back.

Downgrade is refused while there is a value: it is part of a record that nobody may
change.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | None = None
depends_on: str | None = None

_FORMS = r"^(on|off|[0-9]{1,7}\.[0-9]{8}|[0-9]{1,5}/[0-9]{1,5})$"

_CHECKS = {
    "values_are_complete": "(old_value IS NULL) = (new_value IS NULL)",
    "values_have_a_fixed_form": (f"old_value ~ '{_FORMS}' AND new_value ~ '{_FORMS}'"),
}

_REFUSE_DOWNGRADE = """
DO $$
BEGIN
    LOCK TABLE audit_log IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM audit_log WHERE new_value IS NOT NULL) THEN
        RAISE EXCEPTION 'there are recorded values: 0017 has to stay'
            USING ERRCODE = 'restrict_violation';
    END IF;
END
$$
"""

# The function of 0012, but for what it does with a stop that is on.
_OVERRUN = """
CREATE OR REPLACE FUNCTION budget_reservations_overrun() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    why text;
BEGIN
    IF NEW.used_input_tokens > (
        SELECT p.max_input_tokens FROM model_prices p WHERE p.id = NEW.model_price_id
    ) THEN
        why := ' was longer than its price is for: it may have cost more';
    ELSIF NEW.charged_usd > NEW.reserved_usd
       OR NEW.used_input_tokens > NEW.input_tokens
       OR NEW.used_output_tokens > NEW.max_output_tokens THEN
        why := ' used more than was reserved';
    ELSE
        RETURN NULL;
    END IF;
__STOP__
    RETURN NULL;
END;
$$
"""

_NEW_STOP = """\
    -- Without a condition on purpose: if somebody is lifting an earlier stop
    -- right now, this waits and stops again. Always with a new time, also if a stop
    -- is on: whoever saw that one has not seen this. Not now(): that is when this
    -- transaction began, and the other stop may be younger.
    UPDATE app_settings
       SET ai_emergency_stop = true,
           ai_emergency_stopped_at = greatest(
               clock_timestamp(),
               ai_emergency_stopped_at + interval '1 microsecond'
           ),
           ai_emergency_stop_reason = 'reservation ' || NEW.id || why;"""

# Word for word as in 0012.
_OLD_STOP = """\
    -- Without a condition on purpose: if somebody is lifting an earlier stop
    -- right now, this waits and stops again. A stop that is on keeps its
    -- time and reason.
    UPDATE app_settings
       SET ai_emergency_stop_reason = CASE
               WHEN ai_emergency_stop THEN ai_emergency_stop_reason
               ELSE 'reservation ' || NEW.id || why
           END,
           ai_emergency_stop = true;"""


def upgrade() -> None:
    op.execute(_OVERRUN.replace("__STOP__", _NEW_STOP))
    for name in ("old_value", "new_value"):
        op.add_column("audit_log", sa.Column(name, sa.String(64), nullable=True))
    for name, condition in _CHECKS.items():
        op.create_check_constraint(
            op.f(f"ck_audit_log_{name}"), "audit_log", sa.text(condition)
        )


def downgrade() -> None:
    op.execute(_REFUSE_DOWNGRADE)
    op.execute(_OVERRUN.replace("__STOP__", _OLD_STOP))
    for name in _CHECKS:
        op.drop_constraint(op.f(f"ck_audit_log_{name}"), "audit_log", type_="check")
    for name in ("new_value", "old_value"):
        op.drop_column("audit_log", name)
