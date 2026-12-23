"""Shared fixtures.

The most important one is ``_isolate_settings``: it runs around EVERY test
and guarantees that no test can read a real ``.env`` file or inherit a real
environment variable. Tests only ever see the dummy values below.

Database fixtures (``db_engine``, ``db_session``) connect to the throwaway
test database only; see ``tests/support/database.py`` for the guard.
"""

import asyncio
import io
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import create_engine
from app.core.logging import configure_logging
from app.main import create_app
from support.database import (
    START_COMMAND,
    TEST_DB_HOST,
    TEST_DB_PORT,
    TEST_DB_SETTINGS,
    UnsafeTestDatabaseError,
    assert_safe_test_database,
    mark_database_tests,
    rollback_session,
    verify_test_database,
)

# DUMMY, TEST-ONLY VALUES - not secrets. Long enough for the 32-character
# rule. The real passwords exist only in .env, which no test can read.
# pragma: allowlist nextline secret
TEST_POSTGRES_PASSWORD = "test-only-postgres-password-000000000001"
# pragma: allowlist nextline secret
TEST_REDIS_PASSWORD = "test-only-redis-password-0000000000000002"

# Seconds to wait for the test database before giving up with a clear message.
TEST_DB_CONNECT_TIMEOUT = 5.0

SettingsFactory = Callable[..., Settings]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark every test that uses the database with ``db``, automatically.

    ``pytest -m "not db"`` can then leave them out reliably; nobody has to
    remember to add the marker by hand.
    """
    mark_database_tests(items)


@pytest.fixture(autouse=True)
def _isolate_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # 1. Settings() must not look for a .env file.
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    # 2. Settings() must not see variables from the developer's shell.
    for field_name in Settings.model_fields:
        monkeypatch.delenv(field_name.upper(), raising=False)
    # 3. No cached Settings object may leak from one test into the next.
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def make_settings() -> SettingsFactory:
    def _make(**overrides: Any) -> Settings:
        values: dict[str, Any] = {
            "app_env": "test",
            "postgres_password": TEST_POSTGRES_PASSWORD,
            "redis_password": TEST_REDIS_PASSWORD,
            **overrides,
        }
        return Settings(**values)

    return _make


@pytest.fixture
def app(make_settings: SettingsFactory) -> FastAPI:
    return create_app(make_settings())


@pytest.fixture
def log_output(app: FastAPI) -> io.StringIO:
    """Capture everything the app logs, as JSON lines.

    Depends on ``app`` so that it runs AFTER create_app() configured logging
    and can redirect the output into a buffer.
    """
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    return buffer


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client wired straight to the app. No server, no network."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        yield http_client


# --- Test database -----------------------------------------------------------


@pytest.fixture
async def db_engine(make_settings: SettingsFactory) -> AsyncIterator[AsyncEngine]:
    """An engine for the throwaway test database, built by the app's factory.

    Function-scoped on purpose: pytest-asyncio gives every test its own event
    loop, and an asyncpg connection belongs to the loop that opened it. A
    shared engine would hand a later test a connection from a dead loop.
    """
    engine = create_engine(make_settings(**TEST_DB_SETTINGS))
    try:
        # 1. Before any connection: is the target really the test database?
        assert_safe_test_database(engine.url)
        # 2. After connecting: does the server say so too?
        problem: str | None = None
        try:
            await asyncio.wait_for(
                verify_test_database(engine), timeout=TEST_DB_CONNECT_TIMEOUT
            )
        except UnsafeTestDatabaseError:
            raise
        except Exception as exc:
            # Only the type: a driver's message may quote connection details.
            problem = type(exc).__name__
        if problem is not None:
            # Fail, never skip: a skipped database test would look green.
            pytest.fail(
                f"Test database not reachable on {TEST_DB_HOST}:{TEST_DB_PORT} "
                f"({problem}). Start it with: {START_COMMAND}",
                pytrace=False,
            )
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A database session whose changes are rolled back after the test."""
    async with rollback_session(db_engine) as session:
        yield session
