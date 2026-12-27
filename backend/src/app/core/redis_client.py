"""Redis connection.

Creating the client opens no connection; the first command does.
"""

import inspect
from typing import Any

from redis.asyncio import Redis

from app.core.config import Settings

_SOCKET_TIMEOUT_SECONDS = 2.0


def create_redis(settings: Settings) -> Redis:
    return Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password.get_secret_value(),
        socket_connect_timeout=_SOCKET_TIMEOUT_SECONDS,
        socket_timeout=_SOCKET_TIMEOUT_SECONDS,
        decode_responses=True,
    )


async def redis_result(value: Any) -> Any:
    """Await the result of a redis-py call.

    redis-py shares one method signature between its sync and async clients,
    so the type checker sees "a value or something awaitable". This is the
    one place that says: here it is awaitable.
    """
    if inspect.isawaitable(value):
        return await value
    return value


async def ping_redis(client: Redis) -> None:
    """Raise if Redis does not answer PING (wrong password included)."""
    # redis-py shares one method signature between its sync and async
    # clients, so the type says "a bool or something awaitable".
    result = client.ping()
    if inspect.isawaitable(result):
        await result
