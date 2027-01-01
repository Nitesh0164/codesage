"""reservations: calls that never left, real usage, and what an overrun does

Revision: 0012
Follows: 0011

1. ``not_charged``: a dispatched call of which there is proof that nothing ever
   left. The only way for a dispatched call to cost nothing, and it names its
   reason.
2. ``used_*``: the tokens a settled call used. The database checks that the
   charge is not lower than these tokens cost at the price of the
   reservation (``budget_reservations_charge``).
3. ``budget_reservations_overrun``: a call that used more than was reserved,
   in money or in tokens, switches the emergency stop on, in the same
   transaction. The worst case was wrong, so nothing else may be sent until a
   person has looked. It runs at COMMIT: the row of the switches is locked
   last, whatever the service locks in which order.

``budget_reservations_guard`` is replaced by itself plus one allowed way.

Settled reservations have to name their usage from now on. The upgrade is
refused if there are any without: their usage is unknown, and inventing one
is not possible. (Nothing could settle a reservation before this migration.)

Downgrade is refused while there are reservations, like that of ``0011``.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | None = None
depends_on: str | None = None

_TOKENS = (
    "used_input_tokens",
    "used_cached_input_tokens",
    "used_cache_write_tokens",
    "used_output_tokens",
)

# The same text as in 0011 but for __MORE__. 23514 = check_violation.
_GUARD = """
CREATE OR REPLACE FUNCTION budget_reservations_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    stopped boolean;
    -- The day of this transaction, in UTC. Not the application's clock.
    today date := (now() AT TIME ZONE 'UTC')::date;
    price model_prices%ROWTYPE;
    global_month budget_periods%ROWTYPE;
    global_day budget_periods%ROWTYPE;
    account_month budget_periods%ROWTYPE;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'budget_reservations: a reservation is never deleted'
            USING ERRCODE = '23514';
    END IF;

    IF TG_OP = 'INSERT' OR NEW.status = 'dispatched' THEN
        -- FOR SHARE: a stop that is being committed is waited for, and one
        -- that comes later waits for our commit. Once the stop is in, no
        -- new reservation and no dispatch is. What was dispatched before
        -- may still be on its way.
        SELECT s.ai_emergency_stop INTO stopped FROM app_settings s FOR SHARE;
        IF stopped IS DISTINCT FROM false THEN
            RAISE EXCEPTION 'budget_reservations: the emergency stop is on'
                USING ERRCODE = '23514';
        END IF;
    END IF;

    IF TG_OP = 'UPDATE' THEN
        IF (OLD.id, OLD.review_run_id, OLD.model_price_id, OLD.global_month_id,
            OLD.global_day_id, OLD.account_month_id, OLD.input_tokens,
            OLD.max_output_tokens, OLD.reserved_usd, OLD.created_at,
            OLD.expires_at)
           IS DISTINCT FROM
           (NEW.id, NEW.review_run_id, NEW.model_price_id, NEW.global_month_id,
            NEW.global_day_id, NEW.account_month_id, NEW.input_tokens,
            NEW.max_output_tokens, NEW.reserved_usd, NEW.created_at,
            NEW.expires_at) THEN
            RAISE EXCEPTION 'budget_reservations: only the state changes'
                USING ERRCODE = '23514';
        END IF;
        IF (OLD.status, NEW.status) NOT IN (
            ('reserved', 'dispatched'),
            ('reserved', 'released'),
            ('dispatched', 'settled'),
            ('dispatched', 'settled_unknown')__MORE__
        ) THEN
            RAISE EXCEPTION 'budget_reservations: % cannot become %',
                OLD.status, NEW.status USING ERRCODE = '23514';
        END IF;
        IF NEW.status = 'dispatched' AND OLD.expires_at <= clock_timestamp() THEN
            RAISE EXCEPTION 'budget_reservations: expired, cannot be sent any more'
                USING ERRCODE = '23514';
        END IF;
        IF OLD.dispatched_at IS NOT NULL
           AND NEW.dispatched_at IS DISTINCT FROM OLD.dispatched_at THEN
            RAISE EXCEPTION 'budget_reservations: the time of sending is final'
                USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;

    IF NEW.status <> 'reserved' THEN
        RAISE EXCEPTION 'budget_reservations: starts as reserved'
            USING ERRCODE = '23514';
    END IF;

    SELECT p.* INTO price FROM model_prices p WHERE p.id = NEW.model_price_id;
    IF price.id IS NULL OR price.id IS DISTINCT FROM (
        SELECT q.id FROM model_prices q
         WHERE q.model = price.model AND q.effective_from <= now()
         ORDER BY q.effective_from DESC, q.id DESC
         LIMIT 1
    ) THEN
        RAISE EXCEPTION 'budget_reservations: not the price in force'
            USING ERRCODE = '23514';
    END IF;
    IF NEW.input_tokens > price.max_input_tokens THEN
        RAISE EXCEPTION 'budget_reservations: the price is not for this much input'
            USING ERRCODE = '23514';
    END IF;
    -- Multiplied out instead of divided: exact.
    IF NEW.reserved_usd * 1000000 <
       NEW.input_tokens * greatest(price.input_usd_per_mtok,
                                   price.cached_input_usd_per_mtok,
                                   price.cache_write_usd_per_mtok)
       + NEW.max_output_tokens * price.output_usd_per_mtok THEN
        RAISE EXCEPTION 'budget_reservations: less than the worst case'
            USING ERRCODE = '23514';
    END IF;

    SELECT b.* INTO global_month FROM budget_periods b
     WHERE b.id = NEW.global_month_id AND b.scope = 'global' AND b.period = 'month';
    SELECT b.* INTO global_day FROM budget_periods b
     WHERE b.id = NEW.global_day_id AND b.scope = 'global' AND b.period = 'day';
    SELECT b.* INTO account_month FROM budget_periods b
     WHERE b.id = NEW.account_month_id AND b.scope = 'account' AND b.period = 'month';
    IF global_month.id IS NULL OR global_day.id IS NULL OR account_month.id IS NULL
       OR global_day.starts_on <> today
       OR global_month.starts_on <> date_trunc('month', today::timestamp)::date
       OR account_month.starts_on <> global_month.starts_on THEN
        RAISE EXCEPTION 'budget_reservations: not the periods of today'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$
"""
_NOT_CHARGED = """,
            ('dispatched', 'not_charged')"""

_CHARGE = """
CREATE FUNCTION budget_reservations_charge() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    price model_prices%ROWTYPE;
BEGIN
    SELECT p.* INTO price FROM model_prices p WHERE p.id = NEW.model_price_id;
    -- Multiplied out instead of divided: exact. Cached and written input are
    -- parts of the input. Unknown (NULL) is refused as well.
    IF (NEW.charged_usd * 1000000 >=
          (NEW.used_input_tokens - NEW.used_cached_input_tokens
             - NEW.used_cache_write_tokens) * price.input_usd_per_mtok
          + NEW.used_cached_input_tokens * price.cached_input_usd_per_mtok
          + NEW.used_cache_write_tokens * price.cache_write_usd_per_mtok
          + NEW.used_output_tokens * price.output_usd_per_mtok
       ) IS NOT TRUE THEN
        RAISE EXCEPTION 'budget_reservations: charged less than was used'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$
"""

_CHARGE_TRIGGER = """
CREATE TRIGGER budget_reservations_charge
BEFORE UPDATE ON budget_reservations
FOR EACH ROW WHEN (NEW.status = 'settled')
EXECUTE FUNCTION budget_reservations_charge()
"""

_OVERRUN = """
CREATE FUNCTION budget_reservations_overrun() RETURNS trigger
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
    -- Without a condition on purpose: if somebody is lifting an earlier stop
    -- right now, this waits and stops again. A stop that is on keeps its
    -- time and reason.
    UPDATE app_settings
       SET ai_emergency_stop_reason = CASE
               WHEN ai_emergency_stop THEN ai_emergency_stop_reason
               ELSE 'reservation ' || NEW.id || why
           END,
           ai_emergency_stop = true;
    RETURN NULL;
END;
$$
"""

_OVERRUN_TRIGGER = """
CREATE CONSTRAINT TRIGGER budget_reservations_overrun
AFTER UPDATE ON budget_reservations
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NEW.status = 'settled' AND OLD.status <> 'settled')
EXECUTE FUNCTION budget_reservations_overrun()
"""

_REFUSE_DOWNGRADE = """
DO $$
BEGIN
    LOCK TABLE budget_reservations IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM budget_reservations) THEN
        RAISE EXCEPTION 'there are reservations: 0012 has to stay'
            USING ERRCODE = '23514';
    END IF;
END;
$$
"""

_STATES = (
    "(status = 'reserved' AND dispatched_at IS NULL"
    " AND closed_at IS NULL AND charged_usd IS NULL)"
    " OR (status = 'dispatched' AND dispatched_at IS NOT NULL"
    " AND closed_at IS NULL AND charged_usd IS NULL)"
    " OR (status = 'released' AND dispatched_at IS NULL"
    " AND closed_at IS NOT NULL AND charged_usd IS NOT NULL"
    " AND charged_usd = 0)"
    " OR (status = 'settled' AND dispatched_at IS NOT NULL"
    " AND closed_at IS NOT NULL AND charged_usd IS NOT NULL"
    " AND charged_usd > 0)"
    " OR (status = 'settled_unknown' AND dispatched_at IS NOT NULL"
    " AND closed_at IS NOT NULL AND charged_usd IS NOT NULL"
    " AND charged_usd = reserved_usd)"
)
_STATES_NOW = (
    _STATES + " OR (status = 'not_charged' AND dispatched_at IS NOT NULL"
    " AND closed_at IS NOT NULL AND charged_usd IS NOT NULL AND charged_usd = 0)"
)
_STATES_NAME = "ck_budget_reservations_status_matches_columns"


def _set_states(condition: str) -> None:
    op.drop_constraint(op.f(_STATES_NAME), "budget_reservations")
    op.create_check_constraint(op.f(_STATES_NAME), "budget_reservations", condition)


def upgrade() -> None:
    for name in _TOKENS:
        op.add_column("budget_reservations", sa.Column(name, sa.Integer, nullable=True))
    op.add_column(
        "budget_reservations",
        sa.Column("no_charge_reason", sa.String(32), nullable=True),
    )
    _set_states(_STATES_NOW)
    op.create_check_constraint(
        op.f("ck_budget_reservations_usage_when_settled"),
        "budget_reservations",
        "(status = 'settled' AND used_input_tokens IS NOT NULL"
        " AND used_cached_input_tokens IS NOT NULL"
        " AND used_cache_write_tokens IS NOT NULL AND used_output_tokens IS NOT NULL"
        " AND used_input_tokens BETWEEN 1 AND 10000000"
        " AND used_cached_input_tokens >= 0 AND used_cache_write_tokens >= 0"
        " AND used_cached_input_tokens::bigint + used_cache_write_tokens"
        " <= used_input_tokens"
        " AND used_output_tokens BETWEEN 0 AND 10000000)"
        " OR (status <> 'settled' AND used_input_tokens IS NULL"
        " AND used_cached_input_tokens IS NULL"
        " AND used_cache_write_tokens IS NULL AND used_output_tokens IS NULL)",
    )
    op.create_check_constraint(
        op.f("ck_budget_reservations_no_charge_needs_a_reason"),
        "budget_reservations",
        "(status = 'not_charged' AND no_charge_reason IS NOT NULL"
        " AND no_charge_reason = 'never_connected')"
        " OR (status <> 'not_charged' AND no_charge_reason IS NULL)",
    )
    op.execute(_GUARD.replace("__MORE__", _NOT_CHARGED))
    op.execute(_CHARGE)
    op.execute(_CHARGE_TRIGGER)
    op.execute(_OVERRUN)
    op.execute(_OVERRUN_TRIGGER)


def downgrade() -> None:
    op.execute(_REFUSE_DOWNGRADE)
    for name in ("budget_reservations_overrun", "budget_reservations_charge"):
        op.execute(f"DROP TRIGGER {name} ON budget_reservations")
        op.execute(f"DROP FUNCTION {name}()")
    op.execute(_GUARD.replace("__MORE__", ""))
    op.drop_constraint(
        op.f("ck_budget_reservations_no_charge_needs_a_reason"), "budget_reservations"
    )
    op.drop_constraint(
        op.f("ck_budget_reservations_usage_when_settled"), "budget_reservations"
    )
    _set_states(_STATES)
    for name in ("no_charge_reason", *reversed(_TOKENS)):
        op.drop_column("budget_reservations", name)
