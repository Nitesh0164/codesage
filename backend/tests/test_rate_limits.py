"""Rate limits of the HTTP API.

Most tests count in the memory of the process, like the app does before its
startup. The last part runs against the test Redis: what two processes share,
what is in the keys, and that they disappear.
"""

import asyncio
import importlib
import io
import json
import pkgutil
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from limits import RateLimitItemPerMinute, RateLimitItemPerSecond
from pydantic import SecretStr
from redis.asyncio import Redis
from starlette.requests import Request

from app.api import rate_limits
from app.api import routes as route_modules
from app.api.deps import get_login_service, get_webhook_service
from app.api.paths import API_V1_PREFIX
from app.api.rate_limits import (
    ANONYMOUS,
    EXEMPT_PATHS,
    LIMITS,
    READ,
    SIGN_IN,
    SIGN_IN_CALLBACK,
    WEBHOOK,
    WRITE,
    Limit,
    RateLimitedError,
    RateLimiter,
    client_address,
)
from app.auth.session_tokens import csrf_token_for
from app.core.config import Settings
from app.core.errors import ServiceUnavailableError
from app.core.logging import configure_logging
from app.core.redis_client import create_redis, redis_result
from app.main import create_app
from app.services.admin import AdminService
from app.services.webhooks import WebhookService
from support.accounts import MemorySessions
from support.isolation import served_routes
from support.oauth import BASE_URL, GITHUB_USER_ID
from support.webhooks import (
    WEBHOOK_SECRET,
    FakeIntake,
    FakeJobQueue,
    payload_bytes,
    signed_headers,
)

SettingsFactory = Callable[..., Settings]

ME = "/api/v1/me"
CONSENT = "/api/v1/repos/1/consent"
LOGOUT = "/auth/logout"
LOGIN = "/auth/github/login"
CALLBACK = "/auth/github/callback"
WEBHOOKS = "/webhooks/github"
COOKIE = "codesage_session"
# 15 seconds into a minute.
FROZEN = 1_800_000_015.0
# DUMMY, TEST-ONLY VALUE - not a secret.
# pragma: allowlist nextline secret
SECRET = SecretStr("test-only-rate-limit-source-0000000001")


@pytest.fixture
def frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    """The window does not move while a test counts."""
    monkeypatch.setattr(time, "time", lambda: FROZEN)


@pytest.fixture
def sessions() -> MemorySessions:
    return MemorySessions()


@pytest.fixture
def limited_app(
    make_settings: SettingsFactory,
    sessions: MemorySessions,
    monkeypatch: pytest.MonkeyPatch,
    frozen: None,
) -> FastAPI:
    """The real app with tiny limits."""
    for number, name in enumerate(
        (
            "SIGN_IN",
            "SIGN_IN_CALLBACK",
            "READ",
            "WRITE",
            "ANONYMOUS",
            "ADMIN",
            "ADMIN_STOP",
        ),
        start=2,
    ):
        small = replace(getattr(rate_limits, name), rate=RateLimitItemPerMinute(number))
        monkeypatch.setattr(rate_limits, name, small)
    monkeypatch.setattr(
        rate_limits, "WEBHOOK", replace(WEBHOOK, rate=RateLimitItemPerMinute(2))
    )
    app = create_app(make_settings(github_webhook_secret=WEBHOOK_SECRET))
    app.state.session_service = sessions
    app.state.admin_service = AdminService(
        None,  # type: ignore[arg-type]
        admin_github_ids=frozenset(),
    )
    webhooks = WebhookService(
        secret=SecretStr(WEBHOOK_SECRET),
        intake=FakeIntake(),  # type: ignore[arg-type]
        queue=FakeJobQueue(),  # type: ignore[arg-type]
    )
    app.dependency_overrides[get_webhook_service] = lambda: webhooks
    return app


SMALL_READ, SMALL_WRITE, SMALL_ANONYMOUS, SMALL_ADMIN = 4, 5, 6, 7
SMALL_STOP = 8


@pytest.fixture
async def http(limited_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with _client(limited_app) as client:
        yield client


def _client(app: FastAPI, address: str = "192.0.2.7") -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(address, 50_000)),
        base_url=BASE_URL,
    )


def _cookie(token: str) -> dict[str, str]:
    return {"Cookie": f"{COOKIE}={token}"}


async def _statuses(
    client: httpx.AsyncClient, times: int, path: str = ME, **options: Any
) -> list[int]:
    return [(await client.get(path, **options)).status_code for _ in range(times)]


# --- Every route has one ----------


def _limits_of(route: APIRoute) -> list[str]:
    found = []
    pending = list(route.dependant.dependencies)
    while pending:
        dependant = pending.pop()
        if dependant.call in LIMITS:
            found.append(dependant.call.__name__)
        pending.extend(dependant.dependencies)
    return found


def _api_routes() -> list[APIRoute]:
    found: list[APIRoute] = []
    for module in pkgutil.iter_modules(route_modules.__path__):
        for route in importlib.import_module(
            f"app.api.routes.{module.name}"
        ).router.routes:
            assert isinstance(route, APIRoute)
            found.append(route)
    return found


def test_every_route_has_one_limit_or_is_exempt(make_settings: SettingsFactory) -> None:
    # Local: with the pages of the documentation.
    served = {path for _, path in served_routes(create_app(make_settings()))}
    limited = {}
    unlimited = set()
    for route in _api_routes():
        names = _limits_of(route)
        if names:
            # Two would count twice.
            assert len(names) == 1, route.path
            for method in route.methods or ():
                limited[method, route.path] = names[0]
        else:
            unlimited.add(route.path)

    assert unlimited == {"/health", "/ready"}
    with_limit = {path for _, path in limited}
    short = {path.removeprefix(API_V1_PREFIX) for path in served - set(EXEMPT_PATHS)}
    assert short == with_limit
    # No exemption for something that is not there.
    assert set(EXEMPT_PATHS) <= served
    # Which one, for those where it matters most.
    assert limited["GET", LOGIN] == "limit_sign_in"
    assert limited["GET", CALLBACK] == "limit_sign_in_callback"
    assert limited["POST", WEBHOOKS] == "limit_webhook"
    assert {name for (_, path), name in limited.items() if "/admin" in path} == {
        "limit_admin"
    }


def test_the_numbers() -> None:
    limits = [SIGN_IN, SIGN_IN_CALLBACK, READ, WRITE, ANONYMOUS, WEBHOOK]
    limits += [rate_limits.ADMIN, rate_limits.ADMIN_STOP]
    assert {limit.name: limit.rate.amount for limit in limits} == {
        "sign_in": 10,
        "sign_in_callback": 20,
        "read": 240,
        "write": 30,
        "anonymous": 120,
        "webhook": 3000,
        "admin": 120,
        "admin_stop": 30,
    }
    assert {limit.rate.get_expiry() for limit in limits} == {60}
    assert {limit.name for limit in limits if limit.when_down_refuse} == {
        "sign_in",
        "sign_in_callback",
    }


# --- The answer ----------


async def test_above_the_limit_is_429_in_the_usual_form(
    http: httpx.AsyncClient, sessions: MemorySessions
) -> None:
    headers = _cookie(sessions.add())
    assert await _statuses(http, SMALL_READ, headers=headers) == [200] * SMALL_READ

    response = await http.get(ME, headers={**headers, "X-Request-ID": "request-0001"})

    assert response.status_code == 429
    assert response.json() == {
        "error": {
            "code": "rate_limited",
            "message": "Too many requests. Try again later.",
            "request_id": "request-0001",
        }
    }
    assert response.headers["Retry-After"] == "45"
    assert response.headers["Cache-Control"] == "no-store"


async def test_it_says_nothing_about_what_was_asked_for(
    http: httpx.AsyncClient, sessions: MemorySessions
) -> None:
    headers = {**_cookie(sessions.add()), "X-Request-ID": "request-0001"}
    await _statuses(http, SMALL_READ, headers=headers)

    # There is no service behind /repos here: nothing was looked up.
    answers = [
        await http.get(path, headers=headers)
        for path in ("/api/v1/repos/1", "/api/v1/repos/999999", "/api/v1/repos/x", ME)
    ]

    assert {answer.status_code for answer in answers} == {429}
    assert len({answer.content for answer in answers}) == 1
    assert len({answer.headers["Retry-After"] for answer in answers}) == 1


async def test_it_ends(monkeypatch: pytest.MonkeyPatch, frozen: None) -> None:
    limiter = RateLimiter(SECRET)
    limit = Limit("x", RateLimitItemPerMinute(2))
    for _ in range(2):
        await limiter.check(limit, "a")
    with pytest.raises(RateLimitedError):
        await limiter.check(limit, "a")

    # Just after the full minute: no second helping.
    monkeypatch.setattr(time, "time", lambda: FROZEN + 46)
    await limiter.check(limit, "a")
    with pytest.raises(RateLimitedError) as caught:
        await limiter.check(limit, "a")
    assert 1 <= int(caught.value.headers["Retry-After"]) <= 60

    monkeypatch.setattr(time, "time", lambda: FROZEN + 180)
    await limiter.check(limit, "a")


# --- Who is counted ----------


async def test_a_user_is_counted_over_all_sessions_and_addresses(
    limited_app: FastAPI, sessions: MemorySessions
) -> None:
    one, two = sessions.add(user_id=7), sessions.add(user_id=7)
    other = sessions.add(user_id=8)
    async with _client(limited_app) as here, _client(limited_app, "198.51.100.1") as x:
        assert await _statuses(here, 2, headers=_cookie(one)) == [200] * 2
        assert await _statuses(x, 3, headers=_cookie(two)) == [200, 200, 429]
        # Somebody else, from the same address.
        assert await _statuses(here, 1, headers=_cookie(other)) == [200]


async def test_changing_is_counted_apart_from_reading(
    http: httpx.AsyncClient, sessions: MemorySessions
) -> None:
    token = sessions.add()
    await _statuses(http, SMALL_READ + 1, headers=_cookie(token))

    async def sign_out() -> int:
        response = await http.post(
            LOGOUT,
            headers={
                **_cookie(token),
                "Origin": BASE_URL,
                "X-CSRF-Token": csrf_token_for(token),
            },
        )
        # The session goes on, for the sake of the test.
        sessions.add(token)
        return response.status_code

    assert [await sign_out() for _ in range(SMALL_WRITE + 1)] == [
        *[204] * SMALL_WRITE,
        429,
    ]


async def test_a_forged_request_is_refused_as_such_and_not_counted(
    http: httpx.AsyncClient, sessions: MemorySessions
) -> None:
    token = sessions.add()
    for _ in range(SMALL_WRITE + 3):
        response = await http.post(LOGOUT, headers=_cookie(token))
        assert response.json()["error"]["code"] == "csrf_failed"


async def test_without_a_session_the_address_is_counted(limited_app: FastAPI) -> None:
    async with _client(limited_app) as here, _client(limited_app, "198.51.100.1") as x:
        # Whatever it says about itself, and whatever cookie it makes up.
        codes = [
            (
                await here.get(
                    ME,
                    headers={
                        "X-Forwarded-For": f"203.0.113.{number}",
                        "X-Real-IP": f"203.0.113.{number}",
                        "Forwarded": f"for=203.0.113.{number}",
                        **_cookie(f"made-up-{number}"),
                    },
                )
            ).status_code
            for number in range(SMALL_ANONYMOUS + 1)
        ]
        assert codes == [*[401] * SMALL_ANONYMOUS, 429]
        assert await _statuses(x, 1) == [401]


@pytest.mark.parametrize(
    ("peer", "expected"),
    [
        ("192.0.2.7", "192.0.2.7"),
        ("::ffff:192.0.2.7", "192.0.2.7"),
        # One customer, one caller.
        ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"),
        ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
        ("2001:db8:1:3::1", "2001:db8:1:3::/64"),
        ("fe80::1%eth0", "fe80::/64"),
        ("somewhere", "unknown"),
        (None, "unknown"),
    ],
)
def test_the_address(peer: str | None, expected: str) -> None:
    scope = {
        "type": "http",
        "headers": [(b"x-forwarded-for", b"203.0.113.9")],
        "client": None if peer is None else (peer, 1),
    }
    assert client_address(Request(scope)) == expected


PROXY = "172.30.241.2"


def _scope(peer: str | None, *forwarded: str) -> Request:
    return Request(
        {
            "type": "http",
            "headers": [(b"x-forwarded-for", one.encode()) for one in forwarded],
            "client": None if peer is None else (peer, 1),
        }
    )


@pytest.mark.parametrize(
    ("forwarded", "expected"),
    [
        (["203.0.113.9"], "203.0.113.9"),
        # Whatever a caller wrote before it, in one line or in several.
        (["1.1.1.1, 203.0.113.9"], "203.0.113.9"),
        (["1.1.1.1,2.2.2.2 , 203.0.113.9 "], "203.0.113.9"),
        (["1.1.1.1", "203.0.113.9"], "203.0.113.9"),
        (["2001:db8:1:2::9"], "2001:db8:1:2::/64"),
        (["1.1.1.1, ::ffff:203.0.113.9"], "203.0.113.9"),
        # Never the address of the proxy, and never an earlier value.
        ([], "unknown"),
        ([""], "unknown"),
        (["1.1.1.1,"], "unknown"),
        (["1.1.1.1, somebody"], "unknown"),
        (["203.0.113.9:443"], "unknown"),
        (["203.0.113.0/24"], "unknown"),
    ],
)
@pytest.mark.parametrize("peer", [PROXY, f"::ffff:{PROXY}"])
def test_the_proxy_says_who_it_is(
    peer: str, forwarded: list[str], expected: str
) -> None:
    assert client_address(_scope(peer, *forwarded), PROXY) == expected


@pytest.mark.parametrize("peer", ["172.30.241.3", "127.0.0.1", "203.0.113.50"])
def test_nobody_else_can_say_it(peer: str) -> None:
    assert client_address(_scope(peer, "1.1.1.1"), PROXY) == peer
    # Without a proxy not even its address is special.
    assert client_address(_scope(PROXY, "1.1.1.1")) == PROXY
    assert client_address(_scope(None, "1.1.1.1"), PROXY) == "unknown"


def test_a_proxy_with_ipv6() -> None:
    proxy = "fd00::2"
    assert client_address(_scope(proxy, "203.0.113.9"), proxy) == "203.0.113.9"
    # Its neighbour is in the same /64, and somebody else.
    assert client_address(_scope("fd00::3", "1.1.1.1"), proxy) == "fd00::/64"


async def test_behind_the_proxy_everybody_has_their_own_count(
    make_settings: SettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
    frozen: None,
) -> None:
    monkeypatch.setattr(
        rate_limits, "ANONYMOUS", replace(ANONYMOUS, rate=RateLimitItemPerMinute(2))
    )

    async def asked(app: FastAPI, peer: str, forwarded: str) -> list[int]:
        async with _client(app, peer) as http:
            headers = {"X-Forwarded-For": forwarded}
            return await _statuses(http, 3, "/api/v1/repos", headers=headers)

    app = create_app(make_settings(trusted_proxy_ip=PROXY))
    app.state.session_service = MemorySessions()
    for caller in ("203.0.113.1", "203.0.113.2"):
        assert await asked(app, PROXY, caller) == [401, 401, 429]
    # Forged on the way to the proxy: still the same caller.
    assert await asked(app, PROXY, "9.9.9.9, 203.0.113.1") == [429] * 3
    # Past the proxy: one caller, whatever they write.
    assert await asked(app, "172.30.241.9", "8.8.8.1") == [401, 401, 429]
    assert await asked(app, "172.30.241.9", "8.8.8.2") == [429] * 3

    # Not configured: as before, all of them together.
    plain = create_app(make_settings())
    plain.state.session_service = MemorySessions()
    assert await asked(plain, PROXY, "203.0.113.1") == [401, 401, 429]
    assert await asked(plain, PROXY, "203.0.113.2") == [429] * 3


# --- Signing in ----------


class _Login:
    async def start(self, _next: str | None) -> Any:
        raise ServiceUnavailableError("reached")

    async def finish(self, **_: Any) -> Any:
        raise ServiceUnavailableError("reached")


async def test_starting_and_finishing_are_counted_apart(limited_app: FastAPI) -> None:
    limited_app.dependency_overrides[get_login_service] = _Login
    async with _client(limited_app) as http:
        assert await _statuses(http, 3, LOGIN) == [503, 503, 429]
        assert await _statuses(http, 4, CALLBACK) == [503, 503, 503, 429]
    async with _client(limited_app, "198.51.100.1") as neighbour:
        assert await _statuses(neighbour, 1, LOGIN) == [503]


async def test_where_there_is_no_sign_in_there_is_no_limit_to_see(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        rate_limits, "SIGN_IN", replace(SIGN_IN, rate=RateLimitItemPerMinute(1))
    )
    monkeypatch.setattr(
        rate_limits, "ANONYMOUS", replace(ANONYMOUS, rate=RateLimitItemPerMinute(1))
    )
    app = create_app(make_settings(app_base_url="https://codesage.example"))
    async with _client(app) as http:
        for path in (LOGIN, ME):
            assert await _statuses(http, 4, path) == [404] * 4


# --- Administrators ----------


async def test_only_an_administrator_ever_sees_the_limit_of_the_admin_routes(
    limited_app: FastAPI, http: httpx.AsyncClient, sessions: MemorySessions
) -> None:
    token = sessions.add()
    for path in ("/api/v1/admin/audit-log", "/api/v1/admin/nothing-here"):
        for headers in (_cookie(token), {}):
            codes = await _statuses(http, SMALL_ADMIN + 2, path, headers=headers)
            assert set(codes) == {404}

    recorded = []

    class Recording(AdminService):
        async def authorize(self, *args: Any, **kwargs: Any) -> Any:
            recorded.append(kwargs["action"])
            raise ServiceUnavailableError("recorded")

    limited_app.state.admin_service = Recording(
        None,  # type: ignore[arg-type]
        admin_github_ids=frozenset({GITHUB_USER_ID}),
    )
    codes = await _statuses(
        http, SMALL_ADMIN + 2, "/api/v1/admin/audit-log", headers=_cookie(token)
    )
    assert codes == [*[503] * SMALL_ADMIN, 429, 429]
    # What is over the limit writes nothing.
    assert len(recorded) == SMALL_ADMIN


async def test_the_emergency_stop_is_counted_apart(
    limited_app: FastAPI, http: httpx.AsyncClient, sessions: MemorySessions
) -> None:
    done: list[str] = []

    class Counting(AdminService):
        async def authorize(self, *args: Any, **kwargs: Any) -> Any:
            done.append(kwargs["action"])
            raise ServiceUnavailableError("recorded")

    limited_app.state.admin_service = Counting(
        None,  # type: ignore[arg-type]
        admin_github_ids=frozenset({GITHUB_USER_ID}),
    )
    token = sessions.add()
    headers = {
        **_cookie(token),
        "X-CSRF-Token": csrf_token_for(token),
        "Origin": BASE_URL,
    }
    stop = "/api/v1/admin/emergency-stop"

    async def press(path: str) -> int:
        return (await http.post(path, headers=headers)).status_code

    # Everything else is used up, by reading and by lifting the stop.
    await _statuses(http, SMALL_ADMIN, "/api/v1/admin/audit-log", headers=headers)
    assert await press(f"{stop}/lift") == 429
    done.clear()

    assert [await press(stop) for _ in range(SMALL_STOP + 1)] == [
        *[503] * SMALL_STOP,
        429,
    ]
    assert done == ["admin.emergency_stop.set"] * SMALL_STOP

    # For whoever is no administrator it is not there, as often as they ask.
    limited_app.state.admin_service = AdminService(
        None,  # type: ignore[arg-type]
        admin_github_ids=frozenset(),
    )
    assert {await press(stop) for _ in range(SMALL_STOP + 2)} == {404}


# --- Webhooks ----------


async def test_a_webhook_over_the_limit_is_refused_before_its_body_is_read(
    http: httpx.AsyncClient,
) -> None:
    body = payload_bytes()
    for _ in range(2):
        # The signature is still what decides below the limit.
        response = await http.post(WEBHOOKS, content=body)
        assert response.status_code == 401

    read = []

    async def never() -> AsyncIterator[bytes]:
        read.append(True)
        yield body

    response = await http.post(WEBHOOKS, content=never(), headers=signed_headers(body))
    assert response.status_code == 429
    assert read == []


async def test_a_burst_of_deliveries_passes(frozen: None) -> None:
    limiter = RateLimiter(SECRET)
    for _ in range(3000):
        await limiter.check(WEBHOOK, "address:140.82.112.1")
    with pytest.raises(RateLimitedError):
        await limiter.check(WEBHOOK, "address:140.82.112.1")


async def test_health_is_never_limited(http: httpx.AsyncClient) -> None:
    assert set(await _statuses(http, 50, "/api/v1/health")) == {200}


# --- Redis is down ----------


class _Broken:
    """A counter whose Redis fails, or does not answer."""

    def __init__(self, problem: Exception | None) -> None:
        self.problem = problem
        self.asked = 0

    async def hit(self, *_: Any) -> bool:
        self.asked += 1
        if self.problem is None:
            await asyncio.Event().wait()
            raise AssertionError
        raise self.problem


def _broken(limiter: RateLimiter, problem: Exception | None) -> _Broken:
    counter = _Broken(problem)
    limiter._counter = counter  # type: ignore[assignment]
    return counter


@pytest.fixture
def log(limited_app: FastAPI) -> io.StringIO:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    return buffer


async def test_without_redis_only_signing_in_is_refused(
    limited_app: FastAPI,
    http: httpx.AsyncClient,
    sessions: MemorySessions,
    log: io.StringIO,
) -> None:
    limited_app.dependency_overrides[get_login_service] = _Login
    counter = _broken(limited_app.state.rate_limiter, ConnectionRefusedError("x"))
    token = sessions.add()

    assert await _statuses(http, 20, headers=_cookie(token)) == [200] * 20
    assert await _statuses(http, 20) == [401] * 20
    assert (await http.post(WEBHOOKS, content=b"{}")).status_code == 401
    response = await http.post(
        LOGOUT,
        headers={
            **_cookie(token),
            "Origin": BASE_URL,
            "X-CSRF-Token": csrf_token_for(token),
        },
    )
    assert response.status_code == 204
    for path in (LOGIN, CALLBACK):
        refused = await http.get(path)
        assert refused.status_code == 503
        assert "reached" not in refused.text
        assert refused.headers["Retry-After"] == "5"

    # Asked once, then left alone; and one line, not fifty.
    assert counter.asked == 1
    lines = [json.loads(line) for line in log.getvalue().splitlines()]
    [line] = [line for line in lines if line["event"] == "rate_limit_unavailable"]
    assert line["error_type"] == "ConnectionRefusedError"


async def test_redis_is_asked_again_and_the_log_stays_short(
    monkeypatch: pytest.MonkeyPatch, log: io.StringIO
) -> None:
    now = 1000.0
    monkeypatch.setattr(
        rate_limits, "time", type("Clock", (), {"monotonic": lambda: now})
    )
    limiter = RateLimiter(SECRET)
    counter = _broken(limiter, ConnectionRefusedError("x"))
    for _ in range(20):
        await limiter.check(READ, "a")
        now += 5
    assert counter.asked == 20
    # 100 seconds, one line a minute.
    assert log.getvalue().count("rate_limit_unavailable") == 2


async def test_a_redis_that_does_not_answer_holds_nobody_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rate_limits, "REDIS_TIMEOUT_SECONDS", 0.01)
    limiter = RateLimiter(SECRET)
    _broken(limiter, None)
    await asyncio.wait_for(limiter.check(READ, "a"), 2)
    with pytest.raises(ServiceUnavailableError):
        await limiter.check(SIGN_IN, "a")


async def test_a_mistake_of_our_own_is_not_taken_for_an_outage() -> None:
    limiter = RateLimiter(SECRET)
    _broken(limiter, TypeError("a bug"))
    with pytest.raises(TypeError):
        await limiter.check(READ, "a")


# --- What is written down ----------


async def test_the_log_names_nobody(
    http: httpx.AsyncClient, sessions: MemorySessions, log: io.StringIO
) -> None:
    token = sessions.add(user_id=987_654)
    await _statuses(http, SMALL_READ + 2, headers=_cookie(token))
    await _statuses(http, SMALL_ANONYMOUS + 2)

    text = log.getvalue()
    assert text.count('"rate_limited"') == 4
    for secret in (token, "987654", "192.0.2.7"):
        assert secret not in text


# --- With Redis ----------


def _with(redis: Redis) -> RateLimiter:
    limiter = RateLimiter(SECRET)
    limiter.use_redis(redis)
    return limiter


async def _keys(redis: Redis) -> list[str]:
    return sorted(await redis_result(redis.keys("*")))


async def test_processes_count_together_and_never_one_too_many(
    redis_client: Redis,
    make_settings: SettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # This is about the count. On a busy machine 60 answers can take longer than the
    # second after which a request goes on without one (which has its own tests).
    monkeypatch.setattr(rate_limits, "REDIS_TIMEOUT_SECONDS", 30.0)
    second = create_redis(make_settings())
    try:
        processes = [_with(redis_client), _with(second)]
        limit = Limit("x", RateLimitItemPerMinute(20))

        answers = await asyncio.gather(
            *(processes[n % 2].check(limit, "user:7") for n in range(60)),
            return_exceptions=True,
        )

        assert answers.count(None) == 20
        refused = [a for a in answers if isinstance(a, RateLimitedError)]
        assert len(refused) == 40
        assert all(50 <= int(a.headers["Retry-After"]) <= 60 for a in refused)
        # Another caller and another limit have their own count.
        await processes[0].check(limit, "user:8")
        await processes[0].check(Limit("y", limit.rate), "user:7")
    finally:
        await second.aclose()


async def test_the_keys_name_nobody_and_expire(redis_client: Redis) -> None:
    limiter = _with(redis_client)
    await limiter.check(READ, "user:987654")
    await limiter.check(ANONYMOUS, "address:192.0.2.7")

    keys = await _keys(redis_client)
    assert len(keys) == 2
    for key in keys:
        assert key.startswith("codesage:rate_limit:v1:")
        assert "987654" not in key
        assert "192.0.2.7" not in key
        assert 0 < await redis_result(redis_client.ttl(key)) <= 120
    # With another secret the same caller has another key.
    other = RateLimiter(SecretStr("another-test-only-source-000000000002"))
    other.use_redis(redis_client)
    await other.check(READ, "user:987654")
    assert len(await _keys(redis_client)) == 3


async def test_it_ends_in_redis_as_well(redis_client: Redis) -> None:
    limiter = _with(redis_client)
    limit = Limit("x", RateLimitItemPerSecond(2))
    for _ in range(2):
        await limiter.check(limit, "a")
    with pytest.raises(RateLimitedError) as caught:
        await limiter.check(limit, "a")
    assert caught.value.headers["Retry-After"] == "1"

    await asyncio.sleep(2.1)
    await limiter.check(limit, "a")
    assert all(
        [
            await redis_result(redis_client.pttl(key)) > 0
            for key in await _keys(redis_client)
        ]
    )


async def test_the_app_counts_in_redis_from_its_startup_on(
    redis_client: Redis, make_settings: SettingsFactory
) -> None:
    app = create_app(make_settings())
    async with app.router.lifespan_context(app), _client(app) as http:
        assert await _statuses(http, 1) == [401]
        [key] = await _keys(redis_client)
        assert "/anonymous/" in key
        # Its connections are the app's own: nothing else is left open.
        storage = app.state.rate_limiter._counter.storage
        pool = storage.bridge.storage.connection_pool
        assert pool is app.state.redis.connection_pool
