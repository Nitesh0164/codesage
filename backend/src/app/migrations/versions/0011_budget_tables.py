"""budget tables: prices, periods, reservations, quotas, switches

Revision: 0011
Follows: 0010

Five tables. Written by hand; a test compares the result with the models,
whose docstrings say what each table is for. What only the database can
promise is in triggers:

1. ``model_prices_append_only``: a price is never changed or deleted, and a
   new one cannot start in the past.
2. ``budget_periods_guard``: ``reserved_usd`` cannot grow above the limit;
   what was spent never goes down; what a period is never changes, and its
   limit can only be lowered.
3. ``budget_reservations_guard``: a new reservation needs the price in force,
   an amount that covers the worst case, the periods of today, and no
   emergency stop. After that the state only moves forward, and only on the
   allowed ways. Sending is refused once the reservation has expired.
4. ``budget_books_balance``: at COMMIT the amounts of a period equal the sums
   over its reservations, and a new reservation fits into the limits. So a
   reservation that forgot the budget, or a budget that was emptied while
   calls are under way, is rolled back.
5. ``app_settings_guard``: the row of switches cannot be deleted, and the
   emergency stop needs one word: time and reason are filled in.

Like every row trigger, none of them sees TRUNCATE. No code of the
application truncates; the tests do.

One row is created: the switches, with AI and sandbox off. No price is.

Downgrade removes everything. It is refused while there are reservations or
the emergency stop is on: a record of money, or a stop, must not disappear
with a table.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | None = None
depends_on: str | None = None

_TIMESTAMP = sa.DateTime(timezone=True)
_USD = sa.Numeric(18, 8)
_PRICE = sa.Numeric(12, 6)
_NOW = sa.text("now()")

# 23514 = check_violation: the same class of error as a check constraint.
_PRICES_GUARD = """
CREATE FUNCTION model_prices_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'model_prices is append-only' USING ERRCODE = '23514';
    END IF;
    IF NEW.effective_from < now() THEN
        RAISE EXCEPTION 'model_prices: a price cannot start in the past'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$
"""

_PERIODS_GUARD = """
CREATE FUNCTION budget_periods_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'budget_periods: a period is never deleted'
            USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.spent_usd <> 0 OR NEW.reserved_usd <> 0 THEN
            RAISE EXCEPTION 'budget_periods: a period starts at zero'
                USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;
    IF (OLD.id, OLD.scope, OLD.period, OLD.starts_on, OLD.github_account_id,
        OLD.created_at)
       IS DISTINCT FROM
       (NEW.id, NEW.scope, NEW.period, NEW.starts_on, NEW.github_account_id,
        NEW.created_at) THEN
        RAISE EXCEPTION 'budget_periods: only the amounts change'
            USING ERRCODE = '23514';
    END IF;
    IF NEW.limit_usd > OLD.limit_usd THEN
        RAISE EXCEPTION 'budget_periods: a limit can only be lowered'
            USING ERRCODE = '23514';
    END IF;
    IF NEW.spent_usd < OLD.spent_usd THEN
        RAISE EXCEPTION 'budget_periods: what was spent stays spent'
            USING ERRCODE = '23514';
    END IF;
    IF NEW.reserved_usd > OLD.reserved_usd
       AND NEW.spent_usd + NEW.reserved_usd > NEW.limit_usd THEN
        RAISE EXCEPTION 'budget_periods: above the limit'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$
"""

_RESERVATIONS_GUARD = """
CREATE FUNCTION budget_reservations_guard() RETURNS trigger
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
            ('dispatched', 'settled_unknown')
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

# Runs at COMMIT. Amounts and sums are read by ONE statement, so from one
# snapshot, in which every other committed transaction balances. (Two
# statements, or a STABLE function, could see a neighbour's commit in between.)
#
# A new reservation is also measured against the limit here: a transaction
# that settles one call and reserves the next can leave `reserved_usd` as it
# was, and the guard of the periods looks only when it grows.
_BOOKS_BALANCE = """
CREATE FUNCTION budget_books_balance() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    touched bigint[];
BEGIN
    IF TG_TABLE_NAME = 'budget_periods' THEN
        touched := ARRAY[NEW.id];
    ELSE
        touched := ARRAY[NEW.global_month_id, NEW.global_day_id,
                         NEW.account_month_id];
    END IF;
    IF EXISTS (
        SELECT 1
          FROM budget_periods b
         CROSS JOIN LATERAL (
            SELECT coalesce(sum(r.reserved_usd) FILTER (
                       WHERE r.status IN ('reserved', 'dispatched')), 0) AS reserved,
                   coalesce(sum(r.charged_usd), 0) AS spent
              FROM budget_reservations r
             -- A period is only ever in the column of its kind (the guard sees
             -- to it). Written like this, each part can use its index.
             WHERE r.global_month_id = b.id
                OR r.global_day_id = b.id
                OR r.account_month_id = b.id
         ) booked
         WHERE b.id = ANY (touched)
           AND (b.reserved_usd <> booked.reserved OR b.spent_usd <> booked.spent)
    ) THEN
        RAISE EXCEPTION 'budget_periods: the amounts do not match the reservations'
            USING ERRCODE = '23514';
    END IF;
    IF TG_TABLE_NAME = 'budget_reservations' AND TG_OP = 'INSERT' AND EXISTS (
        SELECT 1 FROM budget_periods b
         WHERE b.id = ANY (touched) AND b.spent_usd + b.reserved_usd > b.limit_usd
    ) THEN
        RAISE EXCEPTION 'budget_periods: reserved above the limit'
            USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;
$$
"""

_SETTINGS_GUARD = """
CREATE FUNCTION app_settings_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'app_settings: the row of switches has to stay'
            USING ERRCODE = '23514';
    END IF;
    -- In an emergency "SET ai_emergency_stop = true" has to be enough.
    IF NEW.ai_emergency_stop THEN
        NEW.ai_emergency_stopped_at := coalesce(NEW.ai_emergency_stopped_at, now());
        NEW.ai_emergency_stop_reason :=
            coalesce(NEW.ai_emergency_stop_reason, 'no reason given');
    ELSE
        NEW.ai_emergency_stopped_at := NULL;
        NEW.ai_emergency_stop_reason := NULL;
    END IF;
    RETURN NEW;
END;
$$
"""

# (table, trigger and function, events)
_GUARDS = (
    ("model_prices", "model_prices_append_only", "INSERT OR UPDATE OR DELETE"),
    ("budget_periods", "budget_periods_guard", "INSERT OR UPDATE OR DELETE"),
    ("budget_reservations", "budget_reservations_guard", "INSERT OR UPDATE OR DELETE"),
    ("app_settings", "app_settings_guard", "UPDATE OR DELETE"),
)

# DEFERRABLE INITIALLY DEFERRED: within a transaction the two sides differ for
# a moment, whatever comes first.
_BOOKS_TRIGGER = """
CREATE CONSTRAINT TRIGGER {table}_books_balance
AFTER INSERT OR UPDATE ON {table}
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION budget_books_balance()
"""

_REFUSE_DOWNGRADE = """
DO $$
BEGIN
    -- Nobody adds a reservation between the question and the end of the table.
    LOCK TABLE budget_reservations, app_settings IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM budget_reservations)
       OR EXISTS (SELECT 1 FROM app_settings WHERE ai_emergency_stop) THEN
        RAISE EXCEPTION 'there are reservations or a stop: 0011 has to stay'
            USING ERRCODE = '23514';
    END IF;
END;
$$
"""


def _id() -> sa.Column[int]:
    return sa.Column("id", sa.BigInteger, sa.Identity(always=True), nullable=False)


def _time(name: str) -> sa.Column[object]:
    return sa.Column(name, _TIMESTAMP, server_default=_NOW, nullable=False)


def upgrade() -> None:
    op.create_table(
        "model_prices",
        _id(),
        sa.Column("model", sa.String(64), nullable=False),
        sa.Column("input_usd_per_mtok", _PRICE, nullable=False),
        sa.Column("cached_input_usd_per_mtok", _PRICE, nullable=False),
        sa.Column("cache_write_usd_per_mtok", _PRICE, nullable=False),
        sa.Column("output_usd_per_mtok", _PRICE, nullable=False),
        sa.Column("max_input_tokens", sa.Integer, nullable=False),
        _time("effective_from"),
        _time("created_at"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_model_prices")),
        sa.CheckConstraint(
            "model ~ '^[a-z0-9][a-z0-9._-]*$'",
            name=op.f("ck_model_prices_model_is_a_name"),
        ),
        # The upper bound also refuses NaN (PostgreSQL sorts it above all).
        sa.CheckConstraint(
            "input_usd_per_mtok > 0 AND input_usd_per_mtok <= 10000"
            " AND cached_input_usd_per_mtok > 0 AND cached_input_usd_per_mtok <= 10000"
            " AND cache_write_usd_per_mtok > 0 AND cache_write_usd_per_mtok <= 10000"
            " AND output_usd_per_mtok > 0 AND output_usd_per_mtok <= 10000",
            name=op.f("ck_model_prices_prices_usable"),
        ),
        sa.CheckConstraint(
            "max_input_tokens BETWEEN 1 AND 10000000",
            name=op.f("ck_model_prices_max_input_tokens_range"),
        ),
    )
    op.create_index(
        "ix_model_prices_model_effective_from_id",
        "model_prices",
        ["model", "effective_from", "id"],
    )

    op.create_table(
        "budget_periods",
        _id(),
        sa.Column("scope", sa.String(16), nullable=False),
        sa.Column("period", sa.String(16), nullable=False),
        sa.Column("starts_on", sa.Date, nullable=False),
        sa.Column("github_account_id", sa.BigInteger, nullable=True),
        sa.Column("limit_usd", _USD, nullable=False),
        sa.Column("spent_usd", _USD, server_default=sa.text("0"), nullable=False),
        sa.Column("reserved_usd", _USD, server_default=sa.text("0"), nullable=False),
        _time("created_at"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_budget_periods")),
        sa.UniqueConstraint(
            "scope",
            "period",
            "starts_on",
            "github_account_id",
            name=op.f("uq_budget_periods_scope_period_starts_on_account"),
            postgresql_nulls_not_distinct=True,
        ),
        sa.CheckConstraint(
            "(scope = 'global' AND period IN ('day', 'month')"
            " AND github_account_id IS NULL)"
            " OR (scope = 'account' AND period = 'month'"
            " AND github_account_id IS NOT NULL AND github_account_id > 0)",
            name=op.f("ck_budget_periods_scope_and_period_known"),
        ),
        sa.CheckConstraint(
            "isfinite(starts_on)"
            " AND (period <> 'month' OR extract(day FROM starts_on) = 1)",
            name=op.f("ck_budget_periods_month_starts_on_the_first"),
        ),
        sa.CheckConstraint(
            "limit_usd > 0 AND limit_usd <= 1000000"
            " AND spent_usd >= 0 AND spent_usd <= 1000000"
            " AND reserved_usd >= 0 AND reserved_usd <= 1000000",
            name=op.f("ck_budget_periods_amounts_usable"),
        ),
    )

    op.create_table(
        "budget_reservations",
        _id(),
        # Not a foreign key: runs are deleted after a while.
        sa.Column("review_run_id", sa.BigInteger, nullable=True),
        sa.Column("model_price_id", sa.BigInteger, nullable=False),
        sa.Column("global_month_id", sa.BigInteger, nullable=False),
        sa.Column("global_day_id", sa.BigInteger, nullable=False),
        sa.Column("account_month_id", sa.BigInteger, nullable=False),
        sa.Column("input_tokens", sa.Integer, nullable=False),
        sa.Column("max_output_tokens", sa.Integer, nullable=False),
        sa.Column("reserved_usd", _USD, nullable=False),
        sa.Column(
            "status",
            sa.String(16),
            server_default=sa.text("'reserved'"),
            nullable=False,
        ),
        sa.Column("charged_usd", _USD, nullable=True),
        _time("created_at"),
        sa.Column("expires_at", _TIMESTAMP, nullable=False),
        sa.Column("dispatched_at", _TIMESTAMP, nullable=True),
        sa.Column("closed_at", _TIMESTAMP, nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_budget_reservations")),
        sa.ForeignKeyConstraint(
            ["model_price_id"],
            ["model_prices.id"],
            name=op.f("fk_budget_reservations_model_price_id_model_prices"),
            ondelete="RESTRICT",
        ),
        *(
            sa.ForeignKeyConstraint(
                [column],
                ["budget_periods.id"],
                name=op.f(f"fk_budget_reservations_{column}_budget_periods"),
                ondelete="RESTRICT",
            )
            for column in ("global_month_id", "global_day_id", "account_month_id")
        ),
        sa.CheckConstraint(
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
            " AND charged_usd = reserved_usd)",
            name=op.f("ck_budget_reservations_status_matches_columns"),
        ),
        sa.CheckConstraint(
            "reserved_usd > 0 AND reserved_usd <= 1000000"
            " AND (charged_usd IS NULL OR charged_usd <= 1000000)",
            name=op.f("ck_budget_reservations_amounts_usable"),
        ),
        sa.CheckConstraint(
            "input_tokens BETWEEN 1 AND 10000000"
            " AND max_output_tokens BETWEEN 1 AND 10000000",
            name=op.f("ck_budget_reservations_tokens_range"),
        ),
        sa.CheckConstraint(
            "expires_at > created_at AND isfinite(expires_at)",
            name=op.f("ck_budget_reservations_expires_after_creation"),
        ),
    )
    op.create_index(
        "ix_budget_reservations_open",
        "budget_reservations",
        ["expires_at"],
        postgresql_where=sa.text("status IN ('reserved', 'dispatched')"),
    )
    # The sums of `budget_books_balance`, one index per kind of period.
    for column in ("global_month_id", "global_day_id", "account_month_id"):
        op.create_index(
            f"ix_budget_reservations_{column}", "budget_reservations", [column]
        )

    op.create_table(
        "account_quotas",
        sa.Column(
            "github_account_id", sa.BigInteger, autoincrement=False, nullable=False
        ),
        sa.Column("reviews_per_day", sa.Integer, nullable=False),
        sa.Column("reviews_per_month", sa.Integer, nullable=False),
        _time("created_at"),
        _time("updated_at"),
        sa.PrimaryKeyConstraint("github_account_id", name=op.f("pk_account_quotas")),
        sa.CheckConstraint(
            "github_account_id > 0",
            name=op.f("ck_account_quotas_github_account_id_positive"),
        ),
        sa.CheckConstraint(
            "reviews_per_day >= 0 AND reviews_per_day <= reviews_per_month",
            name=op.f("ck_account_quotas_reviews_usable"),
        ),
    )

    op.create_table(
        "app_settings",
        sa.Column("id", sa.SmallInteger, autoincrement=False, nullable=False),
        *(
            sa.Column(name, sa.Boolean, server_default=sa.text(value), nullable=False)
            for name, value in (
                ("ai_enabled", "false"),
                ("sandbox_enabled", "false"),
                ("signups_enabled", "true"),
                ("ai_emergency_stop", "false"),
            )
        ),
        sa.Column("ai_emergency_stopped_at", _TIMESTAMP, nullable=True),
        sa.Column("ai_emergency_stop_reason", sa.String(200), nullable=True),
        _time("updated_at"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_app_settings")),
        sa.CheckConstraint("id = 1", name=op.f("ck_app_settings_one_row")),
        sa.CheckConstraint(
            "ai_emergency_stop = (ai_emergency_stopped_at IS NOT NULL)"
            " AND ai_emergency_stop = (ai_emergency_stop_reason IS NOT NULL)",
            name=op.f("ck_app_settings_stop_has_time_and_reason"),
        ),
    )
    op.execute("INSERT INTO app_settings (id) VALUES (1)")

    for function in (
        _PRICES_GUARD,
        _PERIODS_GUARD,
        _RESERVATIONS_GUARD,
        _BOOKS_BALANCE,
        _SETTINGS_GUARD,
    ):
        op.execute(function)
    for table, name, events in _GUARDS:
        op.execute(
            f"CREATE TRIGGER {name} BEFORE {events} ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {name}()"
        )
    for table in ("budget_periods", "budget_reservations"):
        op.execute(_BOOKS_TRIGGER.format(table=table))


def downgrade() -> None:
    op.execute(_REFUSE_DOWNGRADE)
    for table in (
        "budget_reservations",
        "budget_periods",
        "model_prices",
        "account_quotas",
        "app_settings",
    ):
        op.drop_table(table)
    for _table, name, _events in _GUARDS:
        op.execute(f"DROP FUNCTION {name}()")
    op.execute("DROP FUNCTION budget_books_balance()")
