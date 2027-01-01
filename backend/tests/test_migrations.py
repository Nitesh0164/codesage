"""The migrations themselves, run against the throwaway test database.

The tables are never created from the models. So two things must hold: the
migrations run (up and down), and what they build is exactly what the
models describe.
"""

import asyncio
import io
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import CheckConstraint, Connection, inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.database import create_engine
from app.models import Base
from support.database import (
    ALEMBIC_INI,
    APP_TABLES,
    BACKEND_DIR,
    DEV_DB_PORT,
    TEST_DB_SETTINGS,
    UnsafeTestDatabaseError,
    assert_safe_test_database,
    downgrade_test_database,
    rebuild_test_schema,
    upgrade_test_database,
)

SettingsFactory = Callable[..., Settings]

VERSIONS_DIR = BACKEND_DIR / "src" / "app" / "migrations" / "versions"


async def _tables(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as connection:
        names = await connection.run_sync(lambda sync: inspect(sync).get_table_names())
    return set(names)


def _differences(connection: Connection) -> list[Any]:
    context = MigrationContext.configure(
        connection, opts={"compare_type": True, "compare_server_default": True}
    )
    return list(compare_metadata(context, Base.metadata))


async def test_migrations_build_exactly_what_the_models_describe(
    db_engine: AsyncEngine, db_schema: None
) -> None:
    async with db_engine.connect() as connection:
        differences = await connection.run_sync(_differences)

    # Empty = a column, type, default, index or constraint added to a model
    # without a migration (or the other way round) would show up here.
    assert differences == []


async def test_every_check_constraint_of_the_models_is_in_the_database(
    db_engine: AsyncEngine, db_schema: None
) -> None:
    # The comparison above does not look at CHECK constraints. This one looks
    # at their names only; what they allow is tested where each table is.
    async with db_engine.connect() as connection:
        found = await connection.execute(
            text(
                "SELECT conrelid::regclass::text, conname FROM pg_constraint "
                "WHERE contype = 'c' AND connamespace = 'public'::regnamespace"
            )
        )
        in_database = {tuple(row) for row in found}

    in_models = {
        (table.name, str(constraint.name))
        for table in Base.metadata.tables.values()
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }
    assert in_models
    assert {
        (table, f"ck_{table}_{name.removeprefix(f'ck_{table}_')}")
        for table, name in in_models
    } == in_database


async def test_second_migration_adds_and_removes_only_the_delivery_table(
    db_engine: AsyncEngine, db_schema: None
) -> None:
    await downgrade_test_database(db_engine, "0001")
    try:
        # Back at 0001: the first two tables are untouched.
        assert await _tables(db_engine) == {
            "alembic_version",
            "installations",
            "repositories",
        }
    finally:
        await upgrade_test_database(db_engine)

    assert await _tables(db_engine) == {"alembic_version", *APP_TABLES}
    async with db_engine.connect() as connection:
        indexes = await connection.run_sync(
            lambda sync: inspect(sync).get_indexes("webhook_deliveries")
        )
        assert await connection.run_sync(_differences) == []
    # The partial index of the sweep: waiting rows only.
    (due,) = [
        index for index in indexes if index["name"] == "ix_webhook_deliveries_due"
    ]
    assert due["column_names"] == ["next_attempt_at"]
    assert "queued" in str(due["dialect_options"]["postgresql_where"])


async def test_third_migration_adds_and_removes_only_the_user_tables(
    db_engine: AsyncEngine, db_schema: None
) -> None:
    await downgrade_test_database(db_engine, "0002")
    try:
        # Back at 0002: users, their tokens and their sessions are gone,
        # everything older is untouched.
        assert await _tables(db_engine) == {
            "alembic_version",
            "installations",
            "repositories",
            "webhook_deliveries",
        }
    finally:
        await upgrade_test_database(db_engine)

    assert await _tables(db_engine) == {"alembic_version", *APP_TABLES}
    async with db_engine.connect() as connection:
        inspector = await connection.run_sync(
            lambda sync: (
                inspect(sync).get_foreign_keys("sessions"),
                inspect(sync).get_foreign_keys("user_credentials"),
                inspect(sync).get_unique_constraints("sessions"),
                inspect(sync).get_indexes("sessions"),
                inspect(sync).get_check_constraints("sessions"),
            )
        )
        assert await connection.run_sync(_differences) == []
    session_keys, credential_keys, unique, indexes, checks = inspector
    # Tokens and sessions never outlive their user.
    for (key,) in (session_keys, credential_keys):
        assert key["referred_table"] == "users"
        assert key["options"]["ondelete"] == "CASCADE"
    assert [u["column_names"] for u in unique] == [["token_sha256"]]
    assert [i["column_names"] for i in indexes if not i["unique"]] == [["user_id"]]
    assert {check["name"] for check in checks} == {
        "ck_sessions_token_sha256_length",
        "ck_sessions_expires_after_creation",
        "ck_sessions_seen_after_creation",
    }


async def test_migrations_run_down_to_nothing_and_up_again(
    db_engine: AsyncEngine, db_schema: None
) -> None:
    assert set(APP_TABLES) <= await _tables(db_engine)

    await downgrade_test_database(db_engine)
    try:
        # Only Alembic's own bookkeeping table is left.
        assert await _tables(db_engine) == {"alembic_version"}
    finally:
        await upgrade_test_database(db_engine)

    assert set(APP_TABLES) <= await _tables(db_engine)


async def test_upgrading_twice_is_harmless(
    db_engine: AsyncEngine, db_schema: None
) -> None:
    await upgrade_test_database(db_engine)

    async with db_engine.connect() as connection:
        version = (
            await connection.execute(text("SELECT version_num FROM alembic_version"))
        ).scalars()
        assert list(version) == ["0019"]


async def test_rebuild_discards_whatever_an_earlier_run_left_in_the_database(
    db_engine: AsyncEngine, db_schema: None
) -> None:
    # A schema that drifted: a stray table and a default that the migration
    # never set. The next test run must not inherit either.
    async with db_engine.begin() as connection:
        await connection.execute(text("CREATE TABLE leftover (id integer)"))
        await connection.execute(
            text("ALTER TABLE repositories ALTER reviews_enabled SET DEFAULT true")
        )

    await rebuild_test_schema(db_engine)

    assert await _tables(db_engine) == {"alembic_version", *APP_TABLES}
    async with db_engine.connect() as connection:
        default = await connection.scalar(
            text(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_name = 'repositories' "
                "AND column_name = 'reviews_enabled'"
            )
        )
        assert default == "false"
        assert await connection.run_sync(_differences) == []


async def test_rebuild_refuses_every_database_but_the_test_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Built from the APPLICATION's default settings: the development port.
    # Directly, because make_settings hands out the test database.
    development = Settings(postgres_password="d" * 32, redis_password="r" * 32)
    engine = create_engine(development)
    assert engine.url.port == DEV_DB_PORT

    # The refusal has to come before anything is sent. If the guard were
    # ever lost, this test fails right here instead of knocking on that
    # database: no engine can open a connection while it runs.
    def must_not_connect(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("a rebuild must be refused before a connection is opened")

    monkeypatch.setattr(AsyncEngine, "connect", must_not_connect)
    monkeypatch.setattr(AsyncEngine, "begin", must_not_connect)
    try:
        with pytest.raises(UnsafeTestDatabaseError, match="port is"):
            await rebuild_test_schema(engine)
    finally:
        await engine.dispose()


def test_every_model_table_is_known_to_the_test_cleanup() -> None:
    # `truncate_app_tables` empties APP_TABLES. A new table that is missing
    # there would keep rows from one test to the next.
    assert set(APP_TABLES) == set(Base.metadata.tables)


def test_revisions_form_one_line_and_are_numbered() -> None:
    scripts = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))

    # One head = no two migrations claim to follow the same parent.
    assert scripts.get_heads() == ["0019"]
    # Each one follows the one before it: 0001 <- 0002 <- 0003 <- ...
    revisions = list(scripts.walk_revisions())
    assert [r.revision for r in revisions] == [
        "0019",
        "0018",
        "0017",
        "0016",
        "0015",
        "0014",
        "0013",
        "0012",
        "0011",
        "0010",
        "0009",
        "0008",
        "0007",
        "0006",
        "0005",
        "0004",
        "0003",
        "0002",
        "0001",
    ]
    assert [r.down_revision for r in revisions] == [
        "0018",
        "0017",
        "0016",
        "0015",
        "0014",
        "0013",
        "0012",
        "0011",
        "0010",
        "0009",
        "0008",
        "0007",
        "0006",
        "0005",
        "0004",
        "0003",
        "0002",
        "0001",
        None,
    ]
    for path in VERSIONS_DIR.glob("0*.py"):
        assert path.name.startswith(f"{path.name[:4]}_")
        source = path.read_text(encoding="utf-8")
        assert f'revision: str = "{path.name[:4]}"' in source
        assert "def downgrade() -> None:" in source


def test_alembic_ini_holds_no_database_address() -> None:
    text_ = ALEMBIC_INI.read_text(encoding="utf-8")
    settings_lines = [
        line for line in text_.splitlines() if line and not line.startswith("#")
    ]

    # The connection comes from the application settings, never from here.
    assert not [line for line in settings_lines if "sqlalchemy.url" in line]
    assert "postgresql" not in "\n".join(settings_lines)
    assert "script_location = app:migrations" in settings_lines


def test_poe_tasks_for_migrations_exist_and_only_upgrade_or_read() -> None:
    pyproject = (BACKEND_DIR / "pyproject.toml").read_text(encoding="utf-8")
    tasks = tomllib.loads(pyproject)["tool"]["poe"]["tasks"]

    assert tasks["db-upgrade"]["cmd"].endswith("alembic.ini upgrade head")
    assert tasks["db-current"]["cmd"].endswith("alembic.ini current")
    # They read .env from the repository root, like `poe dev`.
    assert tasks["db-upgrade"]["cwd"] == tasks["db-current"]["cwd"] == ".."
    # No task that deletes: a downgrade is typed by hand, on purpose.
    assert not [name for name, task in tasks.items() if "downgrade" in str(task)]


# --- env.py without a connection handed in: the path `poe db-upgrade` takes --


def _use_test_database_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Environment variables as `get_settings()` will read them: test values."""
    for name, value in TEST_DB_SETTINGS.items():
        monkeypatch.setenv(name.upper(), str(value))
    monkeypatch.setenv("APP_ENV", "test")
    # Required by the settings, unused here. DUMMY, TEST-ONLY VALUE.
    # pragma: allowlist nextline secret
    monkeypatch.setenv("REDIS_PASSWORD", "test-only-redis-password-0000000000000002")


async def test_env_builds_its_connection_from_the_application_settings(
    db_engine: AsyncEngine,
    db_schema: None,
    make_settings: SettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_test_database_settings(monkeypatch)
    # The settings env.py is about to read must describe the test database.
    assert_safe_test_database(db_engine.url)
    assert make_settings(**TEST_DB_SETTINGS).postgres_port == db_engine.url.port

    # No connection is handed in. Alembic starts its own event loop, so it
    # runs in a thread beside the one of this test.
    printed = io.StringIO()
    await asyncio.to_thread(command.current, Config(str(ALEMBIC_INI), stdout=printed))

    assert "0019 (head)" in printed.getvalue()


async def test_offline_mode_is_refused(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_test_database_settings(monkeypatch)

    # `--sql` would print statements without a database. Not supported.
    with pytest.raises(SystemExit, match="Offline mode"):
        await asyncio.to_thread(
            command.upgrade, Config(str(ALEMBIC_INI)), "head", sql=True
        )


def test_migrations_ship_inside_the_package() -> None:
    # The production image copies `src/` only, so the scripts must live there.
    package = BACKEND_DIR / "src" / "app" / "migrations"
    assert (package / "env.py").is_file()
    assert (package / "script.py.mako").is_file()
    assert [p.name for p in sorted(VERSIONS_DIR.glob("0*.py"))] == [
        "0001_installations_repositories.py",
        "0002_webhook_deliveries.py",
        "0003_users_credentials_sessions.py",
        "0004_repo_access.py",
        "0005_audit_log.py",
        "0006_repo_consents.py",
        "0007_consent_ends_on_suspension.py",
        "0008_reviews_need_consent.py",
        "0009_review_runs.py",
        "0010_authorization_at_receipt.py",
        "0011_budget_tables.py",
        "0012_reservation_outcomes.py",
        "0013_runs_and_usage_ledger.py",
        "0014_review_pipeline.py",
        "0015_findings_and_traces.py",
        "0016_generated_tests.py",
        "0017_audit_values.py",
        "0018_sandbox_executions.py",
        "0019_repository_visibility.py",
    ]
    assert not Path(BACKEND_DIR / "migrations").exists()
