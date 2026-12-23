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

The values below are DUMMY, TEST-ONLY values. They are not secrets, they are
never read from ``.env``, and they must match ``docker-compose.test.yml``
(a guard test compares the two).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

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

# Keyword arguments for the `make_settings` fixture.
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
