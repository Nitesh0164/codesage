"""The test Redis: where it is, and the guard that keeps tests on it.

Same idea as ``support/database.py``. Tests that touch Redis may only talk
to the throwaway container ``codesage_redis_test`` (port 56380). This
matters even more here, because the fixture EMPTIES the database before each
test: pointed at the development Redis, that would delete real data.

Two checks, both before anything is deleted:

1. ``assert_safe_test_redis``: the client's host, port and database number
   must be exactly the test values (an allowlist), checked before any
   command is sent.
2. ``verify_test_redis``: the server must accept the dummy password and
   report the configuration only the test container has (32 MB memory limit,
   persistence off). The development Redis fails both.

The values below are DUMMY, TEST-ONLY values. They are not secrets and must
match ``docker-compose.test.yml`` (a guard test compares the two).
"""

import inspect
from typing import Any

import pytest
from redis.asyncio import Redis

TEST_REDIS_HOST = "127.0.0.1"
TEST_REDIS_PORT = 56380
# DUMMY, TEST-ONLY VALUE - not a secret. The pragma tells detect-secrets so.
# pragma: allowlist nextline secret
TEST_REDIS_PASSWORD = "codesage-dummy-test-only-redis-password-not-a-secret"

# The port of CodeSage's DEVELOPMENT Redis. Tests must never use it.
DEV_REDIS_PORT = 56379

# `--maxmemory 32mb` in docker-compose.test.yml; the development Redis has 96mb.
TEST_REDIS_MAXMEMORY_BYTES = 32 * 1024 * 1024

# Keyword arguments for `Settings`. The `make_settings` fixture uses them as
# its defaults, so a test gets the test Redis unless it names another.
TEST_REDIS_SETTINGS: dict[str, Any] = {
    "redis_host": TEST_REDIS_HOST,
    "redis_port": TEST_REDIS_PORT,
    "redis_password": TEST_REDIS_PASSWORD,
}

# Using one of these fixtures means "this test needs Redis".
REDIS_FIXTURES = frozenset({"redis_client"})


def mark_redis_tests(items: list[pytest.Item]) -> None:
    """Add the ``redis`` marker to every collected test that uses Redis."""
    for item in items:
        if REDIS_FIXTURES & set(getattr(item, "fixturenames", ())):
            item.add_marker(pytest.mark.redis)


class UnsafeTestRedisError(RuntimeError):
    """The connection target is not the dedicated test Redis."""


async def _result(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def assert_safe_test_redis(client: Redis) -> None:
    """Refuse every target except the dedicated test Redis (no I/O)."""
    actual = client.connection_pool.connection_kwargs
    expected = {"host": TEST_REDIS_HOST, "port": TEST_REDIS_PORT, "db": 0}
    for part, wanted in expected.items():
        if actual.get(part, 0 if part == "db" else None) != wanted:
            raise UnsafeTestRedisError(
                f"Refusing to run Redis tests: {part} is {actual.get(part)!r}, "
                f"but the test Redis requires {wanted!r}."
            )


async def verify_test_redis(client: Redis) -> None:
    """Make the server prove it is the test Redis. Raises if it is not."""
    assert_safe_test_redis(client)
    # Fails with an authentication error on any Redis that does not have the
    # dummy password, the development one included.
    await _result(client.ping())
    # One name per call: redis-py 5 types further names incorrectly.
    memory = await _result(client.config_get("maxmemory"))
    persistence = await _result(client.config_get("appendonly"))
    if (
        int(memory.get("maxmemory", -1)) != TEST_REDIS_MAXMEMORY_BYTES
        or persistence.get("appendonly") != "no"
    ):
        raise UnsafeTestRedisError(
            "Refusing to run Redis tests: the server on the test port does "
            "not have the test container's configuration."
        )


async def flush_test_redis(client: Redis) -> None:
    """Empty the test Redis. Both guards run first, every single time."""
    await verify_test_redis(client)
    await _result(client.flushdb())
