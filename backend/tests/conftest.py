"""Shared fixtures.

The most important one is ``_isolate_settings``: it runs around EVERY test
and guarantees that no test can read a real ``.env`` file or inherit a real
environment variable. Tests only ever see the dummy values below.

Database fixtures (``db_engine``, ``db_session``) connect to the throwaway
test database only; see ``tests/support/database.py`` for the guard.
``redis_client`` does the same for the throwaway test Redis.

``http_mock`` runs around every test as well: any outgoing HTTP request that
a test did not explicitly mock fails, so no test can reach the real GitHub.
"""

import asyncio
import io
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.core.database import create_engine, create_session_factory
from app.core.logging import configure_logging
from app.core.redis_client import create_redis
from app.github.app_key import AppPrivateKey
from app.main import create_app
from support.database import (
    START_COMMAND,
    TEST_DB_HOST,
    TEST_DB_PORT,
    TEST_DB_SETTINGS,
    UnsafeTestDatabaseError,
    assert_safe_test_database,
    ensure_test_schema,
    mark_database_tests,
    rollback_session,
    rollback_session_factory,
    truncate_app_tables,
    verify_test_database,
)
from support.isolation import World, build_world
from support.redis import (
    TEST_REDIS_HOST,
    TEST_REDIS_PORT,
    TEST_REDIS_SETTINGS,
    UnsafeTestRedisError,
    assert_safe_test_redis,
    flush_test_redis,
    mark_redis_tests,
)

# DUMMY, TEST-ONLY VALUES - not secrets. Long enough for the 32-character
# rule. The real passwords exist only in .env, which no test can read.
# pragma: allowlist nextline secret
TEST_POSTGRES_PASSWORD = "test-only-postgres-password-000000000001"
# pragma: allowlist nextline secret
TEST_REDIS_PASSWORD = "test-only-redis-password-0000000000000002"

# DUMMY, TEST-ONLY VALUE - not a secret. Stands in for the GitHub webhook
# secret; the real one exists only in .env and at GitHub.
# pragma: allowlist nextline secret
TEST_WEBHOOK_SECRET = "test-only-webhook-secret-00000000000003"

# Seconds to wait for the test database before giving up with a clear message.
TEST_DB_CONNECT_TIMEOUT = 5.0

SettingsFactory = Callable[..., Settings]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark tests by the service they need: ``db`` and ``redis``.

    ``pytest -m "not db and not redis"`` can then leave them out reliably;
    nobody has to remember to add a marker by hand.
    """
    mark_database_tests(items)
    mark_redis_tests(items)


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


SessionFactory = async_sessionmaker[AsyncSession]


@pytest.fixture
async def db_schema(db_engine: AsyncEngine) -> None:
    """The test database has the tables of the newest migration."""
    await ensure_test_schema(db_engine)


@pytest.fixture
async def session_factory(
    db_engine: AsyncEngine, db_schema: None
) -> AsyncIterator[SessionFactory]:
    """Sessions for code that commits; everything is rolled back afterwards."""
    async with rollback_session_factory(db_engine) as factory:
        yield factory


@pytest.fixture
async def committing_sessions(
    db_engine: AsyncEngine, db_schema: None
) -> AsyncIterator[SessionFactory]:
    """Sessions that REALLY commit, each on its own connection.

    For tests about transactions, locks and the worker, where a rollback
    wrapper would hide the very thing under test. The tables are emptied
    before and after.
    """
    await truncate_app_tables(db_engine)
    try:
        yield create_session_factory(db_engine)
    finally:
        await truncate_app_tables(db_engine)


# --- Test Redis ----------------------------------------------------------------


@pytest.fixture
async def redis_client(make_settings: SettingsFactory) -> AsyncIterator[Redis]:
    """A client for the throwaway test Redis, emptied before and after.

    Built by the app's own factory. Function-scoped for the same reason as
    ``db_engine``: a connection belongs to the event loop that opened it.
    """
    client = create_redis(make_settings(**TEST_REDIS_SETTINGS))
    try:
        # 1. Before any command: is the target really the test Redis?
        assert_safe_test_redis(client)
        # 2. The server must prove it too, and only then is it emptied.
        problem: str | None = None
        try:
            await asyncio.wait_for(
                flush_test_redis(client), timeout=TEST_DB_CONNECT_TIMEOUT
            )
        except UnsafeTestRedisError:
            raise
        except Exception as exc:
            problem = type(exc).__name__
        if problem is not None:
            # Fail, never skip: a skipped test would look green.
            pytest.fail(
                f"Test Redis not reachable on {TEST_REDIS_HOST}:{TEST_REDIS_PORT} "
                f"({problem}). Start it with: {START_COMMAND}",
                pytrace=False,
            )
        yield client
        await flush_test_redis(client)
    finally:
        await client.aclose()


# --- GitHub ------------------------------------------------------------------


@pytest.fixture(autouse=True)
def http_mock() -> Iterator[respx.MockRouter]:
    """Intercept every outgoing HTTP request made through httpx.

    ``assert_all_mocked=True``: a request no test registered a route for
    raises an error instead of leaving the machine. Tests that expect GitHub
    calls add routes to this router. The in-process API client is not
    affected, because it never opens a network connection.
    """
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        yield router


@pytest.fixture(scope="session")
def rsa_private_key() -> rsa.RSAPrivateKey:
    """A throwaway RSA key, generated in memory for this test run only.

    No key file is ever committed; a new key is made on every run.
    """
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="session")
def rsa_private_key_pem(rsa_private_key: rsa.RSAPrivateKey) -> bytes:
    # PKCS#1, the "traditional" RSA format: what GitHub's download uses.
    return rsa_private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )


@pytest.fixture
def app_private_key(rsa_private_key: rsa.RSAPrivateKey) -> AppPrivateKey:
    return AppPrivateKey(rsa_private_key)


@pytest.fixture
def app_key_file(tmp_path: Path, rsa_private_key_pem: bytes) -> Path:
    """The throwaway key as a file, in a temporary folder outside the repo."""
    path = tmp_path / "test-only.private-key.pem"
    path.write_bytes(rsa_private_key_pem)
    return path


# --- Tenant isolation ----------------------------------------------------------


async def _world(
    make_settings: SettingsFactory, engine: AsyncEngine, factory: SessionFactory
) -> World:
    # The webhook route needs a secret to verify signatures with.
    app = create_app(make_settings(github_webhook_secret=TEST_WEBHOOK_SECRET))
    log = io.StringIO()
    configure_logging("INFO", "json", stream=log)
    world = await build_world(app, factory, engine=engine)
    world.log = log
    return world


@pytest.fixture
async def world(
    make_settings: SettingsFactory,
    db_engine: AsyncEngine,
    session_factory: SessionFactory,
) -> AsyncIterator[World]:
    """Two installations, five repositories, four people, in the test
    database, behind the real app with the real services. Rolled back
    afterwards. See ``tests/support/isolation.py``."""
    built = await _world(make_settings, db_engine, session_factory)
    try:
        yield built
    finally:
        await built.client.aclose()


@pytest.fixture
async def committed_world(
    make_settings: SettingsFactory,
    db_engine: AsyncEngine,
    committing_sessions: SessionFactory,
) -> AsyncIterator[World]:
    """The same world with sessions that really commit, each on its own
    connection: for requests that run at the same time."""
    built = await _world(make_settings, db_engine, committing_sessions)
    try:
        yield built
    finally:
        await built.client.aclose()
