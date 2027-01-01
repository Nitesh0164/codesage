"""FastAPI dependencies: how routes receive the things they need.

A route declares what it needs as a parameter; FastAPI calls these functions
and passes the result in. Tests replace a dependency with a fake through
``app.dependency_overrides``, so no test needs a real database.
"""

from dataclasses import dataclass
from functools import partial
from typing import Annotated, cast

import structlog
from fastapi import Depends, HTTPException, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.api.paths import API_V1_PREFIX
from app.auth import csrf
from app.core.config import Settings
from app.core.database import ping_database
from app.core.errors import (
    CsrfFailedError,
    NotFoundError,
    ServiceUnavailableError,
    UnauthorizedError,
)
from app.core.redis_client import ping_redis
from app.github.app_auth import GitHubAppAuth
from app.jobs.queue import JobQueue
from app.services.admin import AdminContext, AdminService
from app.services.consents import (
    ConsentService,
    RepositoryConsentService,
    RequestRecord,
)
from app.services.health import CheckFn
from app.services.login import GitHubLoginService
from app.services.repositories import RepositoryService
from app.services.rerun import RerunService
from app.services.run_views import RunViewService
from app.services.sessions import SessionService, SignedInUser
from app.services.usage_views import UsageViewService
from app.services.webhook_deliveries import DeliveryIntake
from app.services.webhooks import WebhookService

log = structlog.get_logger(__name__)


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


def get_login_service(request: Request) -> GitHubLoginService:
    """The sign-in service, where sign-in is allowed and configured."""
    settings = cast(Settings, request.app.state.settings)
    if not settings.sign_in_allowed_here:
        # Local-only until the owner opens it (``sign_in_allowed_here``). Elsewhere the
        # routes answer exactly like a path that does not exist.
        raise NotFoundError()
    service = cast(
        GitHubLoginService | None, getattr(request.app.state, "login_service", None)
    )
    if service is None:
        raise ServiceUnavailableError("Sign in with GitHub is not configured.")
    return service


@dataclass(frozen=True)
class StateCookie:
    """Name and ``Secure`` flag of the cookie that marks a sign-in's browser."""

    name: str
    secure: bool


# `__Host-` is a promise the browser enforces: such a cookie was set over
# https by exactly this host, with Path=/ and no Domain. Another site under
# the same domain cannot plant or overwrite it. Browsers refuse the prefix
# without `Secure`, so plain-http local development uses the bare name.
STATE_COOKIE_NAME = "codesage_oauth"
SECURE_STATE_COOKIE_NAME = "__Host-codesage_oauth"


def get_state_cookie(request: Request) -> StateCookie:
    settings = cast(Settings, request.app.state.settings)
    if settings.secure_cookies:
        return StateCookie(name=SECURE_STATE_COOKIE_NAME, secure=True)
    return StateCookie(name=STATE_COOKIE_NAME, secure=False)


@dataclass(frozen=True)
class SessionCookie:
    """Name and ``Secure`` flag of the cookie that holds a login session."""

    name: str
    secure: bool


SESSION_COOKIE_NAME = "codesage_session"
SECURE_SESSION_COOKIE_NAME = "__Host-codesage_session"


def get_session_cookie(request: Request) -> SessionCookie:
    settings = cast(Settings, request.app.state.settings)
    if settings.secure_cookies:
        return SessionCookie(name=SECURE_SESSION_COOKIE_NAME, secure=True)
    return SessionCookie(name=SESSION_COOKIE_NAME, secure=False)


def get_session_service(request: Request) -> SessionService:
    """The session service, where sign-in is allowed.

    The same gate as ``get_login_service``: where nobody can sign in, no
    session can exist, so a cookie is not even looked up. Such a request
    costs no database query.
    """
    settings = cast(Settings, request.app.state.settings)
    if not settings.sign_in_allowed_here:
        raise NotFoundError()
    return cast(SessionService, request.app.state.session_service)


async def get_optional_user(
    request: Request,
    service: Annotated[SessionService, Depends(get_session_service)],
    cookie: Annotated[SessionCookie, Depends(get_session_cookie)],
) -> SignedInUser | None:
    """The signed-in user of this request, or ``None``.

    This is the ONE place where a session cookie is turned into a user, and
    therefore the one place where the CSRF check lives: a request that
    comes with a valid session and may change something (any method but
    GET, HEAD, OPTIONS) is refused here unless it passes
    ``app.auth.csrf.check_request``. No route can forget the check, because
    no route can learn who the user is without passing through it.
    """
    user = await service.authenticate(request.cookies.get(cookie.name))
    if user is None or request.method in csrf.SAFE_METHODS:
        return user
    settings = cast(Settings, request.app.state.settings)
    problem = csrf.check_request(
        expected_token=user.csrf_token,
        # getlist: ALL values of a header. A repeated header is refused,
        # not resolved by picking one.
        presented=request.headers.getlist(csrf.HEADER_NAME),
        origins=request.headers.getlist("origin"),
        fetch_sites=request.headers.getlist("sec-fetch-site"),
        allowed_origin=settings.app_base_url,
    )
    if problem is not None:
        # Which check failed is logged, not told to the caller.
        log.warning("csrf_rejected", reason=problem.value, user_id=user.user_id)
        raise CsrfFailedError()
    return user


async def get_current_user(
    user: Annotated[SignedInUser | None, Depends(get_optional_user)],
) -> SignedInUser:
    """The signed-in user. 401 without a valid session."""
    if user is None:
        raise UnauthorizedError("Not signed in.")
    return user


def get_repository_service(request: Request) -> RepositoryService:
    return cast(RepositoryService, request.app.state.repository_service)


def get_run_view_service(request: Request) -> RunViewService:
    return cast(RunViewService, request.app.state.run_view_service)


def get_rerun_service(request: Request) -> RerunService:
    return cast(RerunService, request.app.state.rerun_service)


def get_usage_view_service(request: Request) -> UsageViewService:
    return cast(UsageViewService, request.app.state.usage_view_service)


def get_admin_service(request: Request) -> AdminService:
    return cast(AdminService, request.app.state.admin_service)


def get_consent_service(request: Request) -> ConsentService:
    return cast(ConsentService, request.app.state.consent_service)


def get_repository_consent_service(request: Request) -> RepositoryConsentService:
    return cast(RepositoryConsentService, request.app.state.repository_consent_service)


def get_request_record(request: Request) -> RequestRecord:
    """What the audit log may store about this request.

    Taken from the ROUTE, like the admin gate does: the method, the path
    template (``/api/v1/repos/{repo_id}/consent``, not the address the
    caller typed) and the request id the log lines carry.
    """
    route = request.scope["route"]
    return RequestRecord(
        method=request.method,
        route=_route_template(str(route.path)),
        request_id=str(request.state.request_id),
    )


def _route_template(path: str) -> str:
    """A route's path as the code declares it: ``/api/v1/admin/audit-log``.

    The framework hands out a route's path with or without the prefix its
    router was included under, depending on its version. The audit log
    must not change its wording with a library upgrade, so the prefix is
    put in front here if it is missing.
    """
    return path if path.startswith(API_V1_PREFIX) else API_V1_PREFIX + path


async def get_admin(
    request: Request,
    user: Annotated[SignedInUser | None, Depends(get_optional_user)],
    service: Annotated[AdminService, Depends(get_admin_service)],
) -> AdminContext:
    """The administrator behind this request. THE gate of every /admin route.

    Anybody else gets 404: not signed in, signed in but not an admin. The
    same answer an address that does not exist gives, so the admin routes
    cannot be found by trying.

    The request is written to ``audit_log`` before this function returns,
    which is before the route's code runs. FastAPI calls a dependency once
    per request, however many times it is named, so there is one row per
    request.

    What is recorded comes from the ROUTE, not from the request: its name
    (``admin.audit_log.read``) and its path template. The address the
    caller typed, with its query string, is not stored.
    """
    route = request.scope["route"]
    try:
        return await service.authorize(
            user,
            action=str(route.name),
            method=request.method,
            route=_route_template(str(route.path)),
            request_id=str(request.state.request_id),
        )
    except NotFoundError:
        # Exactly what the framework answers for an unknown address, so the
        # two cannot be told apart by their text either.
        raise HTTPException(status_code=404) from None


def get_webhook_service(request: Request) -> WebhookService:
    settings = cast(Settings, request.app.state.settings)
    if settings.github_webhook_secret is None:
        # Without a secret no request can be verified, so none is accepted.
        raise ServiceUnavailableError("GitHub webhooks are not configured.")
    return WebhookService(
        secret=settings.github_webhook_secret,
        intake=DeliveryIntake(
            cast(async_sessionmaker[AsyncSession], request.app.state.session_factory),
            text_version=cast(
                ConsentService, request.app.state.consent_service
            ).current_version,
        ),
        queue=cast(JobQueue, request.app.state.job_queue),
    )


def get_webhook_body_limit(request: Request) -> int:
    return cast(Settings, request.app.state.settings).webhook_max_body_bytes
