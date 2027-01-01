"""Shared fixtures.

The most important one is ``_isolate_settings``: it runs around EVERY test
and guarantees that no test can read a real ``.env`` file or inherit a real
environment variable. Tests only ever see dummy, test-only values.

``make_settings`` is the second line of defence: the settings it hands out
point at the throwaway test PostgreSQL and the throwaway test Redis unless a
test asks for something else by name. The application's own defaults are the
development services, and a test must never reach those by forgetting an
argument.

The connection guard (``support/connection_guard.py``) is the third: from the
moment this file is imported, this process can open PostgreSQL and Redis
connections to the two test services only, whoever asks and with whatever
settings. ``_fail_on_refused_connections`` runs around EVERY test and fails it
if the guard had to refuse something, even if the application swallowed the
error. A test that provokes a refusal on purpose says so with
``expecting_refusals()``.

Database fixtures (``db_engine``, ``db_session``) connect to the throwaway
test database only, and make the server prove that it is the one; see
``tests/support/database.py``. ``redis_client`` does the same for the
throwaway test Redis.

``http_mock`` runs around every test as well: any outgoing HTTP request that
a test did not explicitly mock fails, so no test can reach the real GitHub.
"""

import asyncio
import io
import os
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

from app.core.config import DatabaseSettings, Settings, get_settings
from app.core.database import create_engine, create_session_factory
from app.core.logging import configure_logging
from app.core.redis_client import create_redis
from app.github.app_key import AppPrivateKey
from app.main import create_app
from support import connection_guard, network_guard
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
from support.parts import leave_out_other_parts
from support.redis import (
    TEST_REDIS_HOST,
    TEST_REDIS_PORT,
    TEST_REDIS_SETTINGS,
    UnsafeTestRedisError,
    assert_safe_test_redis,
    flush_test_redis,
    mark_redis_tests,
)

# At import time, not in a fixture and not in a hook: pytest imports this file
# before any test module of the folder, so not even code that runs while a test
# module is imported can connect elsewhere. If the guard cannot be installed,
# this raises and no test runs at all.
connection_guard.install()
# And nothing at all outside this machine: no GitHub, no OpenAI.
network_guard.install()

# The two required passwords come from TEST_DB_SETTINGS and
# TEST_REDIS_SETTINGS: the labelled dummy values of the test containers. The
# real passwords exist only in .env, which no test can read.

# DUMMY, TEST-ONLY VALUE - not a secret. Stands in for the GitHub webhook
# secret; the real one exists only in .env and at GitHub.
# pragma: allowlist nextline secret
TEST_WEBHOOK_SECRET = "test-only-webhook-secret-00000000000003"

# Seconds to wait for the test database before giving up with a clear message.
TEST_DB_CONNECT_TIMEOUT = 5.0

SettingsFactory = Callable[..., Settings]


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Mark tests by the service they need: ``db`` and ``redis``.

    ``pytest -m "not db and not redis"`` can then leave them out reliably;
    nobody has to remember to add a marker by hand.

    With ``CODESAGE_TEST_PART=2/4`` only the files of that part are kept: CI
    runs the parts side by side.
    """
    part = os.environ.get("CODESAGE_TEST_PART")
    if part is not None:
        config.hook.pytest_deselected(items=leave_out_other_parts(items, part))
    mark_database_tests(items)
    mark_redis_tests(items)


def _repair_connection_guard() -> str:
    """Close any gap in the guard and name what was open; "" if nothing was.

    Repaired before anything is reported, so that only the culprit fails. If
    it cannot be repaired this raises, for every test from then on.
    """
    lost = ", ".join(str(point) for point in connection_guard.unguarded())
    if lost:
        connection_guard.install()
    return lost


@pytest.fixture(autouse=True)
def _fail_on_refused_connections() -> Iterator[None]:
    """Fail a test that tried to reach anything but the two test services.

    The guard refused the connection already. This is for the case where the
    application caught the error (a readiness check does) and the test would
    stay green.

    It also checks, before and after the test, that the guard still stands in
    front of the library functions, and repairs it if not. The check before is
    for code outside any test: a test module while it is imported, or a
    fixture that lives longer than one test.

    It must be set up first and torn down last, so that refusals during the
    teardown of other fixtures count as well. Its place in this file does not
    achieve that: pytest sets up the autouse fixtures of a file in the
    alphabetical order of their names. So it asks for no other fixture, and
    every other autouse fixture here asks for this one.
    """
    lost = _repair_connection_guard()
    if lost:
        pytest.fail(
            "Something that ran before this test (the import of a test module, "
            f"or a longer-lived fixture) took the connection guard off: {lost}.",
            pytrace=False,
        )
    yield
    problems = [str(refusal) for refusal in connection_guard.take_unexpected_refusals()]
    if problems:
        problems.append(
            "Build the settings with make_settings(), which names the test "
            "services. If the refusal is the point of the test, wrap that part "
            "in expecting_refusals() from support.connection_guard."
        )
    problems += [
        f"This test tried to reach {host}. Replace whoever is asked there."
        for host in network_guard.take_unexpected()
    ]
    lost = _repair_connection_guard()
    if lost:
        problems.append(
            f"This test took the connection guard off and did not put it back: {lost}."
        )
    if problems:
        pytest.fail("\n".join(problems), pytrace=False)


@pytest.fixture(autouse=True)
def _isolate_settings(
    _fail_on_refused_connections: None, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    # 1. Settings() must not look for a .env file.
    for kind in (Settings, DatabaseSettings):
        monkeypatch.setitem(kind.model_config, "env_file", None)
    # 2. Settings() must not see variables from the developer's shell.
    for field_name in Settings.model_fields:
        monkeypatch.delenv(field_name.upper(), raising=False)
    # 3. No cached Settings object may leak from one test into the next.
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def make_settings() -> SettingsFactory:
    """Build ``Settings`` for a test. Without arguments: the test services.

    The application's defaults for PostgreSQL and Redis are the DEVELOPMENT
    services. If this factory left them alone, any test that builds the app
    from ``make_settings()`` and lets the app open its own connection would
    knock on the development database. So the test values are the default
    here: host, port, user, database name and the dummy passwords of the two
    throwaway containers (``TEST_DB_SETTINGS`` and ``TEST_REDIS_SETTINGS``).

    The caller's keyword arguments come last and win. A test that needs
    another target, for example to show that a guard refuses it, has to
    spell that target out.
    """

    def _make(**overrides: Any) -> Settings:
        values: dict[str, Any] = {
            "app_env": "test",
            **TEST_DB_SETTINGS,
            **TEST_REDIS_SETTINGS,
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
    # The test values are make_settings' default anyway. They are named here
    # as well: this fixture must stay on the test database even if that
    # default were ever changed.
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
    # Named explicitly for the same reason as in ``db_engine``.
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
def http_mock(_fail_on_refused_connections: None) -> Iterator[respx.MockRouter]:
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
