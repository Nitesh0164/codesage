"""FastAPI dependencies: how routes receive the things they need.

A route declares what it needs as a parameter; FastAPI calls these functions
and passes the result in. Tests replace a dependency with a fake through
``app.dependency_overrides``, so no test needs a real database.
"""

from functools import partial
from typing import Annotated, cast

from fastapi import Depends, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.database import ping_database
from app.core.errors import ServiceUnavailableError
from app.core.redis_client import ping_redis
from app.github.app_auth import GitHubAppAuth
from app.jobs.queue import JobQueue
from app.services.health import CheckFn
from app.services.webhook_deliveries import DeliveryIntake
from app.services.webhooks import WebhookService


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


def get_github_app_auth(request: Request) -> GitHubAppAuth:
    """The service that issues installation tokens.

    For services and jobs only. No route may return what it hands out.
    """
    auth = cast(GitHubAppAuth | None, request.app.state.github_app_auth)
    if auth is None:
        raise ServiceUnavailableError("The GitHub App is not configured.")
    return auth


def get_webhook_service(request: Request) -> WebhookService:
    settings = cast(Settings, request.app.state.settings)
    if settings.github_webhook_secret is None:
        # Without a secret no request can be verified, so none is accepted.
        raise ServiceUnavailableError("GitHub webhooks are not configured.")
    return WebhookService(
        secret=settings.github_webhook_secret,
        intake=DeliveryIntake(
            cast(async_sessionmaker[AsyncSession], request.app.state.session_factory)
        ),
        queue=cast(JobQueue, request.app.state.job_queue),
    )


def get_webhook_body_limit(request: Request) -> int:
    return cast(Settings, request.app.state.settings).webhook_max_body_bytes
