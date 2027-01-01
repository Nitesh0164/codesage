"""The test database: where it is, and the guard that keeps tests on it.

Tests that touch PostgreSQL may only ever talk to ONE place: the throwaway
container ``codesage_postgres_test`` (see ``backend/docker-compose.test.yml``).
Two checks enforce that, and both must pass before a test gets a connection:

1. ``assert_safe_test_database`` looks at the connection URL *before* any
   connection is opened. It is an allowlist: host, port, user and database
   must be exactly the test values. The development database (port 55432)
   or any other local PostgreSQL can therefore never be the target.
2. ``verify_test_database`` asks the server itself who it is, after
   connecting, in case something unexpected listens on the test port.

These two run inside the database fixtures. A connection opened any other way
is covered by ``support/connection_guard.py``, for the whole test process.

The values below are DUMMY, TEST-ONLY values. They are not secrets, they are
never read from ``.env``, and they must match ``docker-compose.test.yml``
(a guard test compares the two).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import URL, Connection, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[2]
ALEMBIC_INI = BACKEND_DIR / "alembic.ini"

TEST_DB_HOST = "127.0.0.1"
TEST_DB_PORT = 55433
TEST_DB_USER = "codesage_test"
TEST_DB_NAME = "codesage_test"
# DUMMY, TEST-ONLY VALUE - not a secret. The pragma tells detect-secrets so.
# pragma: allowlist nextline secret
TEST_DB_PASSWORD = "codesage-dummy-test-only-password-not-a-secret"

# The port of CodeSage's DEVELOPMENT database. Tests must never use it.
DEV_DB_PORT = 55432

START_COMMAND = "uv run poe test-up"

# Keyword arguments for `Settings`. The `make_settings` fixture uses them as
# its defaults, so a test gets the test database unless it names another.
TEST_DB_SETTINGS: dict[str, Any] = {
    "postgres_host": TEST_DB_HOST,
    "postgres_port": TEST_DB_PORT,
    "postgres_user": TEST_DB_USER,
    "postgres_db": TEST_DB_NAME,
    "postgres_password": TEST_DB_PASSWORD,
}


# Using one of these fixtures means "this test needs the database".
DATABASE_FIXTURES = frozenset({"db_engine", "db_session"})


def mark_database_tests(items: list[pytest.Item]) -> None:
    """Add the ``db`` marker to every collected test that uses the database."""
    for item in items:
        if DATABASE_FIXTURES & set(getattr(item, "fixturenames", ())):
            item.add_marker(pytest.mark.db)


class UnsafeTestDatabaseError(RuntimeError):
    """The connection target is not the dedicated test database."""


def assert_safe_test_database(url: URL) -> None:
    """Refuse every target except the dedicated test database.

    The message names the offending part but never the password.
    """
    expected = {
        "host": TEST_DB_HOST,
        "port": TEST_DB_PORT,
        "username": TEST_DB_USER,
        "database": TEST_DB_NAME,
    }
    actual = {
        "host": url.host,
        "port": url.port,
        "username": url.username,
        "database": url.database,
    }
    for part, wanted in expected.items():
        if actual[part] != wanted:
            raise UnsafeTestDatabaseError(
                f"Refusing to run database tests: {part} is {actual[part]!r}, "
                f"but the test database requires {wanted!r}."
            )


async def verify_test_database(engine: AsyncEngine) -> None:
    """Connect, then make the server confirm it is the test database."""
    async with engine.connect() as connection:
        row = (
            await connection.execute(text("SELECT current_database(), current_user"))
        ).one()
    if (row[0], row[1]) != (TEST_DB_NAME, TEST_DB_USER):
        raise UnsafeTestDatabaseError(
            "Refusing to run database tests: the server on the test port is "
            f"database {row[0]!r} / user {row[1]!r}, not the test database."
        )


@asynccontextmanager
async def rollback_session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session whose work is ALWAYS undone when the block ends.

    One connection, one outer transaction that is never committed. The
    session joins it with a SAVEPOINT, so code under test may call
    ``session.commit()`` as usual: that only releases the savepoint. At the
    end the outer transaction is rolled back and the database is exactly as
    it was. PostgreSQL rolls back CREATE TABLE and other DDL as well.
    """
    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(
            bind=connection,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        )
        try:
            yield session
        finally:
            await session.close()
            await transaction.rollback()


@asynccontextmanager
async def rollback_session_factory(
    engine: AsyncEngine,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Like ``rollback_session``, for code that opens its own sessions.

    Every session the factory creates uses the same connection and the same
    outer transaction. A ``commit`` inside the code under test releases a
    SAVEPOINT only; at the end everything is rolled back.
    """
    async with engine.connect() as connection:
        transaction = await connection.begin()
        try:
            yield async_sessionmaker(
                bind=connection,
                join_transaction_mode="create_savepoint",
                expire_on_commit=False,
            )
        finally:
            await transaction.rollback()


# --- Schema: the migrations, run against the test database ------------------

# The tables the migrations create, children first (the order for TRUNCATE).
APP_TABLES = (
    "usage_ledger",
    "budget_reservations",
    "budget_periods",
    "model_prices",
    "account_quotas",
    "app_settings",
    "audit_log",
    "consent_text_activations",
    "findings",
    "tool_calls",
    "sandbox_executions",
    "generated_tests",
    "pull_requests",
    "review_runs",
    "repo_consents",
    "repo_access",
    "sessions",
    "user_credentials",
    "users",
    "webhook_deliveries",
    "repositories",
    "installations",
)

_migrated = False


def alembic_config(connection: Connection) -> Config:
    """Alembic's configuration, bound to a connection the caller checked.

    ``migrations/env.py`` uses exactly this connection, so the migrations
    can only ever reach the database the guard has approved.
    """
    config = Config(str(ALEMBIC_INI))
    config.attributes["connection"] = connection
    return config


async def upgrade_test_database(engine: AsyncEngine, revision: str = "head") -> None:
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: command.upgrade(alembic_config(sync), revision)
        )


async def downgrade_test_database(engine: AsyncEngine, revision: str = "base") -> None:
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: command.downgrade(alembic_config(sync), revision)
        )


async def rebuild_test_schema(engine: AsyncEngine) -> None:
    """Empty the test database completely, then run every migration.

    The test container can live for days. If the schema were kept, an edit
    to a migration script would go unnoticed here and only show up on a
    fresh database. Rebuilding makes every run start like CI does.
    """
    # Destructive, so both guards run again right here.
    assert_safe_test_database(engine.url)
    await verify_test_database(engine)
    async with engine.begin() as connection:
        await connection.execute(text("DROP SCHEMA public CASCADE"))
        await connection.execute(text("CREATE SCHEMA public"))
    await upgrade_test_database(engine)


async def ensure_test_schema(engine: AsyncEngine) -> None:
    """Rebuild the test schema from the migrations, once per test run."""
    global _migrated
    if not _migrated:
        await rebuild_test_schema(engine)
        _migrated = True


async def truncate_app_tables(engine: AsyncEngine) -> None:
    """Empty the application tables (for tests that really commit)."""
    assert_safe_test_database(engine.url)
    async with engine.begin() as connection:
        # Table names come from the constant above, never from input.
        await connection.execute(
            text(f"TRUNCATE {', '.join(APP_TABLES)} RESTART IDENTITY")  # noqa: S608
        )
        # Not empty after the migrations either: "v1" is in force.
        await connection.execute(
            text("INSERT INTO consent_text_activations (version_number) VALUES (1)")
        )
        # The row of switches: AI and sandbox off, no emergency stop.
        await connection.execute(text("INSERT INTO app_settings (id) VALUES (1)"))
