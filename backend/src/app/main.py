"""Application factory.

``create_app`` builds a fully configured FastAPI app from a Settings object.
Nothing happens at import time: importing this module reads no environment
variable and opens no connection. Tests call ``create_app`` with their own
settings; uvicorn calls it with none and gets the real ones.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import structlog
from fastapi import FastAPI

from app import __version__
from app.api.error_handlers import register_error_handlers
from app.api.middleware import RequestContextMiddleware
from app.api.paths import API_V1_PREFIX
from app.api.rate_limits import RateLimiter
from app.api.routes import (
    admin,
    auth,
    consent,
    health,
    me,
    repos,
    rerun,
    runs,
    usage,
    webhooks,
)
from app.core.body_limit import BodyLimitMiddleware
from app.core.config import Settings, get_settings
from app.core.database import create_engine, create_session_factory
from app.core.logging import configure_logging
from app.core.redis_client import create_redis
from app.github.app_auth import build_github_app_auth
from app.github.rate_limit import RateLimits
from app.jobs.queue import create_job_queue
from app.services.accounts import build_login_service
from app.services.admin import AdminService
from app.services.admin_check import build_live_admin_verifier
from app.services.consents import ConsentService, RepositoryConsentService
from app.services.repositories import RepositoryService
from app.services.rerun import RerunService
from app.services.review_quota import QuotaDefaults
from app.services.run_views import RunViewService
from app.services.sessions import SessionService
from app.services.usage_views import UsageViewService

log = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Runs once: the part before ``yield`` at startup, the rest at shutdown."""
    settings: Settings = app.state.settings
    # Again, on purpose. A server may set up its own logging between
    # create_app() and startup (uvicorn does when it is handed a finished app
    # object), which would switch its access log back on. Startup is the last
    # moment before the first request, so the final word is ours.
    configure_logging(settings.log_level, settings.log_format)
    # Neither call opens a connection yet. If PostgreSQL or Redis is down the
    # app still starts, and /ready reports it.
    app.state.engine = create_engine(settings)
    app.state.session_factory = create_session_factory(app.state.engine)
    app.state.redis = create_redis(settings)
    # From here on all processes count together.
    app.state.rate_limiter.use_redis(app.state.redis)
    # The queue has its own Redis client (arq needs raw bytes, the client
    # above decodes text). It connects on the first enqueue, not here.
    app.state.job_queue = create_job_queue(settings)
    # Looks sessions up in PostgreSQL. Needs no secret, so it always exists.
    app.state.session_service = SessionService(
        app.state.session_factory, idle=timedelta(hours=settings.session_idle_hours)
    )
    # What a signed-in user may see. "Fresh enough" is the same limit the
    # access sync works with.
    # Which consent text is the current one: from the settings, once.
    app.state.consent_service = ConsentService(
        text_version=settings.consent_text_version
    )
    current_text = app.state.consent_service.current_version
    app.state.repository_service = RepositoryService(
        app.state.session_factory,
        max_age=timedelta(minutes=settings.access_max_age_minutes),
        text_version=current_text,
    )
    app.state.run_view_service = RunViewService(
        app.state.session_factory,
        max_age=timedelta(minutes=settings.access_max_age_minutes),
    )
    # The same defaults as the worker and the budget count with.
    quota = QuotaDefaults(
        reviews_per_day=settings.quota_reviews_per_day,
        reviews_per_month=settings.quota_reviews_per_month,
    )
    app.state.rerun_service = RerunService(
        app.state.session_factory,
        max_age=timedelta(minutes=settings.access_max_age_minutes),
        text_version=current_text,
        quota=quota,
        enqueue=app.state.job_queue.enqueue_review_run,
    )
    app.state.usage_view_service = UsageViewService(
        app.state.session_factory,
        quota=quota,
        account_month_usd=settings.budget_account_monthly_usd,
    )
    # Who is an administrator is decided here, once, from the settings.
    app.state.admin_service = AdminService(
        app.state.session_factory,
        admin_github_ids=settings.admin_ids(),
        text_version=current_text,
    )
    try:
        # Loads the App's private key if GitHub is configured (None
        # otherwise). A missing or invalid key stops the startup here, with
        # a message that names the setting and nothing else. Inside the
        # `try`, so the two clients above are still closed in that case.
        # What GitHub tells one client about its limits, all of them respect.
        limits = RateLimits(app.state.redis)
        app.state.github_app_auth = build_github_app_auth(
            settings, app.state.redis, limits=limits
        )
        # None unless client id, client secret and an encryption key are set.
        # A sign-in queues the user's access sync through the job queue.
        app.state.login_service = build_login_service(
            settings,
            app.state.redis,
            app.state.session_factory,
            app.state.job_queue.enqueue_access_sync,
        )
        # Gives and withdraws consent. Asks GitHub with the user's own
        # token first; without the settings for that (None) it refuses.
        app.state.repository_consent_service = RepositoryConsentService(
            app.state.session_factory,
            texts=app.state.consent_service,
            max_age=timedelta(minutes=settings.access_max_age_minutes),
            verifier=build_live_admin_verifier(
                settings, app.state.session_factory, limits=limits
            ),
        )
        log.info(
            "app_started",
            version=__version__,
            app_env=settings.app_env.value,
            openai_live=settings.openai_live,
            github_app_configured=app.state.github_app_auth is not None,
            github_sign_in_configured=app.state.login_service is not None,
            storage_encryption_configured=bool(settings.encryption_keys()),
            github_sign_in_allowed=settings.sign_in_allowed_here,
            admins_configured=len(settings.admin_ids()),
        )
        yield
    finally:
        await app.state.job_queue.aclose()
        await app.state.redis.aclose()
        await app.state.engine.dispose()
        log.info("app_stopped")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)

    docs_enabled = settings.docs_enabled
    app = FastAPI(
        title="CodeSage API",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs" if docs_enabled else None,
        openapi_url="/api/openapi.json" if docs_enabled else None,
        redoc_url=None,
    )
    app.state.settings = settings
    # The password is only the source of the key that hides who is counted: every
    # process has it, and it is not among the data in Redis.
    app.state.rate_limiter = RateLimiter(settings.redis_password)

    # The one that is added last stands outside: it has the request id and the log line.
    app.add_middleware(BodyLimitMiddleware, counted_elsewhere={"/webhooks/github"})
    app.add_middleware(RequestContextMiddleware)
    register_error_handlers(app)
    app.include_router(health.router, prefix=API_V1_PREFIX)
    app.include_router(me.router, prefix=API_V1_PREFIX)
    app.include_router(repos.router, prefix=API_V1_PREFIX)
    app.include_router(runs.router, prefix=API_V1_PREFIX)
    app.include_router(rerun.router, prefix=API_V1_PREFIX)
    app.include_router(usage.router, prefix=API_V1_PREFIX)
    app.include_router(consent.router, prefix=API_V1_PREFIX)
    app.include_router(admin.router, prefix=API_V1_PREFIX)
    # No version prefix: this URL is registered at GitHub and must not move.
    app.include_router(webhooks.router)
    # No version prefix either: the callback URL is registered at GitHub.
    app.include_router(auth.router)
    return app
