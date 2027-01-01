"""The test-database guard and the fixtures built on it.

The first half needs no database: it proves that the guard refuses every
target except the dedicated test database. The second half runs against the
real throwaway PostgreSQL (``uv run poe test-up``) and is marked ``db``
automatically because it uses ``db_engine`` or ``db_session``.
"""

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings
from app.core.database import create_engine, ping_database
from app.main import create_app
from support.database import (
    DEV_DB_PORT,
    TEST_DB_HOST,
    TEST_DB_NAME,
    TEST_DB_PASSWORD,
    TEST_DB_PORT,
    TEST_DB_SETTINGS,
    TEST_DB_USER,
    UnsafeTestDatabaseError,
    assert_safe_test_database,
    mark_database_tests,
    rollback_session,
    verify_test_database,
)

SettingsFactory = Callable[..., Settings]


def _url(**overrides: Any) -> URL:
    parts: dict[str, Any] = {
        "drivername": "postgresql+asyncpg",
        "username": TEST_DB_USER,
        "password": TEST_DB_PASSWORD,
        "host": TEST_DB_HOST,
        "port": TEST_DB_PORT,
        "database": TEST_DB_NAME,
        **overrides,
    }
    return URL.create(**parts)


# --- The guard (no database needed) --------------------------------------------


def test_guard_accepts_the_test_database() -> None:
    assert_safe_test_database(_url())


@pytest.mark.parametrize(
    ("override", "part"),
    [
        # CodeSage's development database.
        ({"port": DEV_DB_PORT}, "port"),
        ({"database": "codesage"}, "database"),
        ({"username": "codesage"}, "username"),
        # Any other PostgreSQL on the machine or on the network.
        ({"port": 5432}, "port"),
        ({"port": None}, "port"),
        ({"host": "localhost"}, "host"),
        ({"host": "db.example.com"}, "host"),
        ({"host": None}, "host"),
        ({"database": "postgres"}, "database"),
        ({"database": "codesage_test_2"}, "database"),
        ({"username": "postgres"}, "username"),
    ],
)
def test_guard_refuses_everything_else(override: dict[str, Any], part: str) -> None:
    with pytest.raises(UnsafeTestDatabaseError) as caught:
        assert_safe_test_database(_url(**override))

    message = str(caught.value)
    assert part in message
    assert TEST_DB_PASSWORD not in message


def test_test_database_is_not_the_development_database(
    make_settings: SettingsFactory,
) -> None:
    development = Settings(postgres_password="d" * 32, redis_password="r" * 32)
    test = make_settings(**TEST_DB_SETTINGS)

    assert TEST_DB_PORT != DEV_DB_PORT
    assert development.postgres_port == DEV_DB_PORT
    assert test.postgres_port != development.postgres_port
    assert test.postgres_db != development.postgres_db
    assert test.postgres_user != development.postgres_user


async def test_guard_also_covers_an_engine_built_from_default_settings() -> None:
    # The APPLICATION's default settings point at the development database.
    # They are built directly, because make_settings hands out the test
    # database. The guard must stop such an engine before a connection is
    # attempted. Building the engine opens none, and the guard only reads
    # the address.
    development = Settings(postgres_password="d" * 32, redis_password="r" * 32)
    assert development.postgres_port == DEV_DB_PORT
    engine = create_engine(development)

    try:
        with pytest.raises(UnsafeTestDatabaseError, match="port is"):
            assert_safe_test_database(engine.url)
    finally:
        await engine.dispose()


async def test_make_settings_without_arguments_is_the_test_database(
    make_settings: SettingsFactory,
) -> None:
    # What a test gets when it names no target at all: an engine the app
    # builds from it must pass the guard.
    settings = make_settings()
    engine = create_engine(settings)

    try:
        assert_safe_test_database(engine.url)
    finally:
        await engine.dispose()
    assert settings.postgres_port != DEV_DB_PORT
    assert settings == make_settings(**TEST_DB_SETTINGS)


async def test_an_explicit_override_of_make_settings_still_wins(
    make_settings: SettingsFactory,
) -> None:
    # A test may still name another target on purpose, for example a port
    # nothing listens on. What it does not name stays on the test values.
    settings = make_settings(postgres_port=9, postgres_db="somewhere_else")
    engine = create_engine(settings)

    try:
        assert (engine.url.port, engine.url.database) == (9, "somewhere_else")
        assert (engine.url.host, engine.url.username) == (TEST_DB_HOST, TEST_DB_USER)
        # The guard is not fooled by where the settings came from.
        with pytest.raises(UnsafeTestDatabaseError, match="port is"):
            assert_safe_test_database(engine.url)
    finally:
        await engine.dispose()


async def test_server_identity_check_refuses_a_wrong_database() -> None:
    class _Result:
        def one(self) -> tuple[str, str]:
            return ("codesage", "codesage")

    class _Connection:
        async def __aenter__(self) -> "_Connection":
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def execute(self, statement: object) -> _Result:
            return _Result()

    class _Engine:
        def connect(self) -> _Connection:
            return _Connection()

    with pytest.raises(UnsafeTestDatabaseError, match="not the test database"):
        await verify_test_database(_Engine())  # type: ignore[arg-type]


def test_database_tests_are_marked_db_automatically() -> None:
    class _Item:
        def __init__(self, *fixturenames: str) -> None:
            self.fixturenames = list(fixturenames)
            self.markers: list[str] = []

        def add_marker(self, marker: pytest.MarkDecorator) -> None:
            self.markers.append(marker.name)

    uses_engine = _Item("make_settings", "db_engine")
    uses_session = _Item("db_session")
    plain = _Item("make_settings", "client")

    mark_database_tests([uses_engine, uses_session, plain])  # type: ignore[list-item]

    assert uses_engine.markers == ["db"]
    assert uses_session.markers == ["db"]
    assert plain.markers == []


# --- Against the real test database (marked `db`) ----------------------------


async def test_fixture_connects_to_the_test_database(db_engine: AsyncEngine) -> None:
    async with db_engine.connect() as connection:
        row = (
            await connection.execute(
                text("SELECT current_database(), current_user, version()")
            )
        ).one()

    assert (row[0], row[1]) == (TEST_DB_NAME, TEST_DB_USER)
    assert row[2].startswith("PostgreSQL 16.")
    assert (db_engine.url.host, db_engine.url.port) == (TEST_DB_HOST, TEST_DB_PORT)


async def test_ping_database_works_against_real_postgres(
    db_engine: AsyncEngine,
) -> None:
    await ping_database(db_engine)


async def test_session_changes_are_rolled_back(db_engine: AsyncEngine) -> None:
    async with rollback_session(db_engine) as session:
        await session.execute(text("CREATE TABLE fixture_probe (id int PRIMARY KEY)"))
        await session.execute(text("INSERT INTO fixture_probe VALUES (1), (2)"))
        # Code under test is allowed to commit; inside the fixture that only
        # releases a savepoint.
        await session.commit()
        count = (
            await session.execute(text("SELECT count(*) FROM fixture_probe"))
        ).scalar_one()
        assert count == 2

    async with rollback_session(db_engine) as session:
        exists = (
            await session.execute(text("SELECT to_regclass('public.fixture_probe')"))
        ).scalar_one()
        assert exists is None


async def test_db_session_fixture_runs_queries(db_session: AsyncSession) -> None:
    assert (await db_session.execute(text("SELECT 40 + 2"))).scalar_one() == 42


async def test_ready_wires_the_real_dependencies_to_the_test_database(
    db_engine: AsyncEngine, make_settings: SettingsFactory
) -> None:
    # No dependency override here: the route goes through get_engine,
    # get_redis and get_readiness_checks exactly as in production.
    class _FakeRedis:
        async def ping(self) -> bool:
            return True

        async def aclose(self) -> None:
            return None

    app = create_app(make_settings(**TEST_DB_SETTINGS))

    async with app.router.lifespan_context(app):
        # The engine the app built for itself must pass the same guard.
        assert_safe_test_database(app.state.engine.url)
        # This test is about PostgreSQL and is marked `db` only, so it must
        # not need the test Redis too. The client the lifespan created has
        # never connected; close it and put a fake in its place.
        await app.state.redis.aclose()
        app.state.redis = _FakeRedis()

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            response = await client.get("/api/v1/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"postgres": "ok", "redis": "ok"},
    }


async def test_a_forgotten_transaction_is_ended_by_the_database(
    db_engine: AsyncEngine,
) -> None:
    # A stuck process must not hold a budget row for as long as it lives.
    async with db_engine.connect() as connection:
        shown = await connection.execute(
            text("SHOW idle_in_transaction_session_timeout")
        )

    assert shown.scalar_one() == "1min"
