"""How many requests one caller may make, and what happens above that.

Every route names exactly one of the ``limit_*`` dependencies below, or is on
``EXEMPT_PATHS``; a test walks all routes of the app.

Why not slowapi's own decorator: slowapi 0.1.10 builds its storage with
``limits.storage.storage_from_string`` and calls ``limiter.hit(...)`` without
``await``, also for ``async`` routes. With Redis that is a blocking network call
on the event loop: while one request waits for it, all others stand still. The
library underneath it, ``limits``, has an asynchronous half (``limits.aio``),
and that is what is used here, on the Redis connections the app has anyway.

**Counting.** A sliding window: the count of the last minute is weighted, so
nobody gets the double amount around the full minute. One Lua script in Redis
checks and counts in a single step, so two processes cannot both take the last
place, and every key expires by itself after two windows. A refused request is
not counted.

**Who is counted.** A signed-in user by the user id, whatever number of
sessions they have; everybody else by the address. Redis gets neither: the key
holds an HMAC of it. A plain hash would not hide an address, there are only
four billion of them to try.

**Redis is down.** Then nobody can count, and each limit says what follows
(``when_down_refuse``):

- signing in is refused (503). It keeps its one-time state in Redis and could
  not work anyway.
- everything else goes on. A webhook that is refused is lost, and GitHub does
  not repeat it. Withdrawing a consent, switching reviews off and signing out
  must never depend on Redis; whoever does it has a valid session and CSRF
  token. Reading only reads.

After a failure Redis is left alone for a few seconds. Otherwise every request
would wait for the same timeout.
"""

import asyncio
import hashlib
import hmac
import math
import time
from collections.abc import Mapping
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address, IPv6Network, ip_address
from typing import Annotated, ClassVar, cast

import structlog
from fastapi import Depends, Request
from limits import RateLimitItem, RateLimitItemPerMinute
from limits.aio.storage import MemoryStorage, RedisStorage
from limits.aio.strategies import SlidingWindowCounterRateLimiter
from pydantic import SecretStr
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.api.deps import get_admin_service, get_login_service, get_optional_user
from app.auth.csrf import SAFE_METHODS
from app.core.config import Settings
from app.core.errors import AppError, ServiceUnavailableError
from app.services.admin import AdminService
from app.services.login import GitHubLoginService
from app.services.sessions import SignedInUser

log = structlog.get_logger(__name__)

# `v1` is the version of the key layout.
KEY_PREFIX = "codesage:rate_limit:v1"

# The longest a request waits for its count.
REDIS_TIMEOUT_SECONDS = 1.0
# After a failure: how long Redis is not asked again ...
PAUSE_SECONDS = 5.0
# ... and how often that is logged at most.
LOG_INTERVAL_SECONDS = 60.0


@dataclass(frozen=True)
class Limit:
    # Part of the key: each limit counts for itself.
    name: str
    rate: RateLimitItem
    when_down_refuse: bool = False


# A person signs in once, maybe twice. Ten a minute leave room for an office
# behind one address, and cap the states kept in Redis (ten minutes each) at
# about a hundred per address.
SIGN_IN = Limit("sign_in", RateLimitItemPerMinute(10), when_down_refuse=True)
# Counted apart, so that somebody who only starts sign-ins cannot keep the
# neighbours behind the same address from finishing theirs. Each call may ask
# GitHub.
SIGN_IN_CALLBACK = Limit(
    "sign_in_callback", RateLimitItemPerMinute(20), when_down_refuse=True
)
# The dashboard needs a handful per page: four a second, all the time, is no
# person any more.
READ = Limit("read", RateLimitItemPerMinute(240))
# Switches and consents, by hand. Most of them ask GitHub.
WRITE = Limit("write", RateLimitItemPerMinute(30))
# Without a valid session these routes say 401 and nothing else. The frontend
# asks once per page load.
ANONYMOUS = Limit("anonymous", RateLimitItemPerMinute(120))
# Each request writes a row to the audit log.
ADMIN = Limit("admin", RateLimitItemPerMinute(120))
# Counted apart: whatever else an administrator, or a page of theirs that asks too
# often, has used up, the emergency stop still works.
ADMIN_STOP = Limit("admin_stop", RateLimitItemPerMinute(30))
# The name of its route (``api/routes/admin.py``).
STOP_ROUTE = "admin.emergency_stop.set"
# 50 a second, and all 3000 may come at once. GitHub lets one user create about
# 80 things (pull requests, comments) a minute, so this is some 35 users of
# CodeSage at GitHub's own limit at the same time. All of GitHub's deliveries
# come from few addresses and count together. It is only there to stop a flood.
# Counting just the deliveries with a wrong signature would be worse: anybody
# can point a webhook of their own at CodeSage, and GitHub would send those
# from the same addresses as the real ones.
WEBHOOK = Limit("webhook", RateLimitItemPerMinute(3000))

# No limit, each for a reason. Full paths, as the app serves them.
EXEMPT_PATHS: Mapping[str, str] = {
    "/api/v1/health": "asked by the orchestrator; a refusal would look like a crash",
    "/api/v1/ready": "the same",
    "/api/docs": "a fixed page, not served in production",
    "/docs/oauth2-redirect": "a fixed page, not served in production",
    "/api/openapi.json": "a fixed document, not served in production",
}


class RateLimitedError(AppError):
    """Too many requests. Says nothing about what was asked for."""

    status_code: ClassVar[int] = 429
    code: ClassVar[str] = "rate_limited"
    default_message: ClassVar[str] = "Too many requests. Try again later."

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__()
        self._retry_after = retry_after_seconds

    @property
    def headers(self) -> Mapping[str, str]:
        return {"Retry-After": str(self._retry_after)}


class RateLimiter:
    """One per process. The counts are shared through Redis.

    Until ``use_redis`` is called (at startup, before the first request) it
    counts in the memory of this process.
    """

    def __init__(self, secret: SecretStr) -> None:
        # Derived, so the key is of no use for anything else.
        self._key = hmac.digest(
            secret.get_secret_value().encode(), b"codesage rate limit v1", "sha256"
        )
        self._counter = SlidingWindowCounterRateLimiter(MemoryStorage())
        self._paused_until = -math.inf
        self._log_again_at = -math.inf

    def use_redis(self, redis: Redis) -> None:
        """Count in Redis, on the connections of this client. Opens none."""
        storage = RedisStorage(
            # Only says which kind of storage. Where it is, and the password,
            # are in the pool.
            "async+redis://",
            implementation="redispy",
            key_prefix=KEY_PREFIX,
            # The options are typed as plain values, but this one is read.
            connection_pool=redis.connection_pool,  # type: ignore[arg-type]
        )
        self._counter = SlidingWindowCounterRateLimiter(storage)

    async def check(self, limit: Limit, caller: str) -> None:
        """Count this request, or raise: 429 above the limit, 503 if it cannot
        be counted and the limit does not go without."""
        if time.monotonic() < self._paused_until:
            self._uncounted(limit)
            return
        who = hmac.new(self._key, caller.encode(), hashlib.sha256).hexdigest()
        problem: str | None = None
        retry_after = 0
        try:
            async with asyncio.timeout(REDIS_TIMEOUT_SECONDS):
                if not await self._counter.hit(limit.rate, limit.name, who):
                    stats = await self._counter.get_window_stats(
                        limit.rate, limit.name, who
                    )
                    wait = math.ceil(stats.reset_time - time.time())
                    retry_after = min(max(wait, 1), limit.rate.get_expiry())
        except (RedisError, OSError, TimeoutError) as exc:
            problem = type(exc).__name__
        if problem is not None:
            self._pause(problem)
            self._uncounted(limit)
        elif retry_after:
            raise RateLimitedError(retry_after)

    def _pause(self, problem: str) -> None:
        now = time.monotonic()
        self._paused_until = now + PAUSE_SECONDS
        if now >= self._log_again_at:
            self._log_again_at = now + LOG_INTERVAL_SECONDS
            log.error("rate_limit_unavailable", error_type=problem)

    def _uncounted(self, limit: Limit) -> None:
        if limit.when_down_refuse:
            raise ServiceUnavailableError(retry_after_seconds=math.ceil(PAUSE_SECONDS))


def client_address(request: Request, trusted_proxy: str | None = None) -> str:
    """Who is at the other end of the connection. THE one place for that.

    ``X-Forwarded-For`` is not read: anybody can send one, and would be a new
    caller with every request. The one exception is a connection that comes from
    ``trusted_proxy`` itself (Caddy). There only the LAST value counts: a proxy
    writes at the end, what stands before it came from the caller. Ours throws
    that away in any case (``frontend/Caddyfile``).
    """
    host = request.client.host if request.client is not None else ""
    address = _parsed(host)
    if trusted_proxy is not None and address == ip_address(trusted_proxy):
        values = request.headers.getlist("x-forwarded-for")
        address = _parsed(values[-1].rpartition(",")[2].strip() if values else "")
    if address is None:
        # No TCP connection, or a proxy that does not say. All of them together.
        return "unknown"
    if isinstance(address, IPv6Address):
        # A single customer has at least a /64, and with it more addresses than
        # anybody can count.
        return str(IPv6Network((int(address), 64), strict=False))
    return str(address)


def _parsed(text: str) -> IPv4Address | IPv6Address | None:
    try:
        address = ip_address(text)
    except ValueError:
        return None
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _by_address(request: Request) -> str:
    settings = cast(Settings, request.app.state.settings)
    return f"address:{client_address(request, settings.trusted_proxy_ip)}"


def get_rate_limiter(request: Request) -> RateLimiter:
    return cast(RateLimiter, request.app.state.rate_limiter)


Limiter = Annotated[RateLimiter, Depends(get_rate_limiter)]
# Finding out who it is includes the CSRF check, so that one comes first, and
# what it refuses does not use up the user's requests.
OptionalUser = Annotated[SignedInUser | None, Depends(get_optional_user)]
# Where there is no sign-in the answer is its usual one (404), never 429: that
# would tell that the address exists.
SignInExists = Annotated[GitHubLoginService, Depends(get_login_service)]


async def limit_sign_in(
    request: Request, limiter: Limiter, _service: SignInExists
) -> None:
    await limiter.check(SIGN_IN, _by_address(request))


async def limit_sign_in_callback(
    request: Request, limiter: Limiter, _service: SignInExists
) -> None:
    await limiter.check(SIGN_IN_CALLBACK, _by_address(request))


async def limit_user(request: Request, limiter: Limiter, user: OptionalUser) -> None:
    """For everything a signed-in user does. The method decides which limit, so
    a route cannot name the wrong one."""
    if user is None:
        await limiter.check(ANONYMOUS, _by_address(request))
        return
    limit = READ if request.method in SAFE_METHODS else WRITE
    await limiter.check(limit, f"user:{user.user_id}")


async def limit_admin(
    request: Request,
    limiter: Limiter,
    user: OptionalUser,
    admins: Annotated[AdminService, Depends(get_admin_service)],
) -> None:
    """Before the gate (``get_admin``), which writes to the audit log.

    Whoever is no administrator is let through to the gate, and gets its 404
    every time. A 429 would tell them that there is something.
    """
    if user is not None and admins.is_admin(user):
        is_stop = request.scope["route"].name == STOP_ROUTE
        limit = ADMIN_STOP if is_stop else ADMIN
        await limiter.check(limit, f"user:{user.user_id}")


async def limit_webhook(request: Request, limiter: Limiter) -> None:
    """Before the body is read."""
    await limiter.check(WEBHOOK, _by_address(request))


LIMITS = frozenset(
    {limit_sign_in, limit_sign_in_callback, limit_user, limit_admin, limit_webhook}
)
