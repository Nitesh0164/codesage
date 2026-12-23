"""The guard that keeps Redis tests on the throwaway test Redis.

The first part needs no Redis at all: the guard inspects a client without
sending a command. The last tests (marked ``redis`` automatically) run
against the real test container.
"""

from collections.abc import Callable
from typing import Any

import pytest
from redis.asyncio import Redis

from app.core.config import Settings
from app.core.redis_client import create_redis
from support.redis import (
    DEV_REDIS_PORT,
    TEST_REDIS_HOST,
    TEST_REDIS_MAXMEMORY_BYTES,
    TEST_REDIS_PASSWORD,
    TEST_REDIS_PORT,
    TEST_REDIS_SETTINGS,
    UnsafeTestRedisError,
    assert_safe_test_redis,
    flush_test_redis,
    mark_redis_tests,
    verify_test_redis,
)

SettingsFactory = Callable[..., Settings]


def _client(**overrides: Any) -> Redis:
    values: dict[str, Any] = {
        "host": TEST_REDIS_HOST,
        "port": TEST_REDIS_PORT,
        "db": 0,
        # DUMMY, TEST-ONLY VALUE (the labelled constant from support.redis).
        "password": TEST_REDIS_PASSWORD,
        **overrides,
    }
    # Creating a client opens no connection.
    return Redis(**values)


def test_guard_accepts_the_test_redis() -> None:
    assert_safe_test_redis(_client())


@pytest.mark.parametrize(
    ("override", "part"),
    [
        ({"port": DEV_REDIS_PORT}, "port"),
        ({"port": 6379}, "port"),
        ({"host": "localhost"}, "host"),
        ({"host": "redis"}, "host"),
        ({"db": 1}, "db"),
    ],
)
def test_guard_refuses_everything_else(override: dict[str, Any], part: str) -> None:
    with pytest.raises(UnsafeTestRedisError, match=f"{part} is"):
        assert_safe_test_redis(_client(**override))


def test_test_redis_is_not_the_development_redis(
    make_settings: SettingsFactory,
) -> None:
    assert TEST_REDIS_PORT != DEV_REDIS_PORT
    # The app's default settings point at the development Redis ...
    assert make_settings().redis_port == DEV_REDIS_PORT
    # ... and a client built from them is refused.
    with pytest.raises(UnsafeTestRedisError):
        assert_safe_test_redis(create_redis(make_settings()))


def test_guard_accepts_a_client_built_by_the_app_factory(
    make_settings: SettingsFactory,
) -> None:
    assert_safe_test_redis(create_redis(make_settings(**TEST_REDIS_SETTINGS)))


class _Server:
    """Answers like a Redis server with the given configuration."""

    def __init__(self, config: dict[str, str]) -> None:
        self.connection_pool = _client().connection_pool
        self.config = config
        self.flushed = False

    async def ping(self) -> bool:
        return True

    async def config_get(self, name: str) -> dict[str, str]:
        return {name: self.config[name]} if name in self.config else {}

    async def flushdb(self) -> bool:
        self.flushed = True
        return True


@pytest.mark.parametrize(
    "config",
    [
        # The development Redis: 96 MB and an append-only file.
        {"maxmemory": str(96 * 1024 * 1024), "appendonly": "yes"},
        {"maxmemory": str(TEST_REDIS_MAXMEMORY_BYTES), "appendonly": "yes"},
        {"maxmemory": "0", "appendonly": "no"},
        {},
    ],
)
async def test_server_with_another_configuration_is_never_emptied(
    config: dict[str, str],
) -> None:
    server = _Server(config)

    with pytest.raises(UnsafeTestRedisError, match="configuration"):
        await flush_test_redis(server)  # type: ignore[arg-type]

    assert server.flushed is False


async def test_server_with_the_test_configuration_is_emptied() -> None:
    server = _Server({"maxmemory": str(TEST_REDIS_MAXMEMORY_BYTES), "appendonly": "no"})

    await flush_test_redis(server)  # type: ignore[arg-type]

    assert server.flushed is True


async def test_wrong_target_is_refused_before_any_command_is_sent() -> None:
    server = _Server({"maxmemory": str(TEST_REDIS_MAXMEMORY_BYTES), "appendonly": "no"})
    server.connection_pool = _client(port=DEV_REDIS_PORT).connection_pool

    async def must_not_run(*args: Any) -> Any:
        pytest.fail("no command may be sent to a Redis that is not the test Redis")

    server.ping = must_not_run  # type: ignore[method-assign]
    server.flushdb = must_not_run  # type: ignore[method-assign]

    with pytest.raises(UnsafeTestRedisError, match="port is"):
        await flush_test_redis(server)  # type: ignore[arg-type]


def test_redis_tests_are_marked_redis_automatically() -> None:
    class _Item:
        def __init__(self, fixturenames: tuple[str, ...]) -> None:
            self.fixturenames = fixturenames
            self.markers: list[str] = []

        def add_marker(self, marker: pytest.MarkDecorator) -> None:
            self.markers.append(marker.name)

    uses_redis = _Item(("redis_client", "make_settings"))
    plain = _Item(("make_settings",))

    mark_redis_tests([uses_redis, plain])  # type: ignore[list-item]

    assert uses_redis.markers == ["redis"]
    assert plain.markers == []


# --- Against the real test Redis (marked `redis`) --------------------------------


async def test_fixture_connects_to_the_test_redis(redis_client: Redis) -> None:
    await verify_test_redis(redis_client)
    info = await redis_client.info("server")

    assert info["redis_version"].startswith("7.")
    assert await redis_client.dbsize() == 0


async def test_fixture_starts_every_test_with_an_empty_redis(
    redis_client: Redis,
) -> None:
    # Whatever another test left behind is gone, and what this test writes
    # is removed by the fixture afterwards.
    assert await redis_client.dbsize() == 0
    await redis_client.set("codesage:test:leftover", "1")


async def test_test_redis_keeps_nothing_on_disk(redis_client: Redis) -> None:
    config: dict[str, str] = {}
    for name in ("save", "appendonly", "maxmemory-policy"):
        config.update(await redis_client.config_get(name))

    assert config == {"save": "", "appendonly": "no", "maxmemory-policy": "noeviction"}
