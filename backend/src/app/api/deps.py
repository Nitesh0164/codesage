"""FastAPI dependencies: how routes receive the things they need.

A route declares what it needs as a parameter; FastAPI calls these functions
and passes the result in. Tests replace a dependency with a fake through
``app.dependency_overrides``, so no test needs a real database.
"""

from functools import partial
from typing import Annotated, cast

from fastapi import Depends, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.database import ping_database
from app.core.redis_client import ping_redis
from app.services.health import CheckFn


def get_engine(request: Request) -> AsyncEngine:
    # Created once at startup (see app.main.lifespan) and shared.
    return cast(AsyncEngine, request.app.state.engine)


def get_redis(request: Request) -> Redis:
    return cast(Redis, request.app.state.redis)


def get_readiness_checks(
    engine: Annotated[AsyncEngine, Depends(get_engine)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> dict[str, CheckFn]:
    # partial(f, x) is "f with its first argument already filled in": the
    # health service can then call each check without knowing what it checks.
    return {
        "postgres": partial(ping_database, engine),
        "redis": partial(ping_redis, redis),
    }
