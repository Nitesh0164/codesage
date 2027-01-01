"""``GET /api/v1/me`` and ``POST /auth/logout`` over HTTP, and the CSRF check.

No database: the session service is replaced by an in-memory one. The real
one is tested in test_sessions_service.py, and everything together in
test_session_flow.py.
"""

import importlib
import io
import json
import pkgutil
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.requests import Request

from app.api import deps
from app.api import routes as route_modules
from app.api.deps import SessionCookie, get_current_user, get_optional_user
from app.auth.session_tokens import csrf_token_for, new_session_token
from app.core.config import Settings
from app.core.errors import CsrfFailedError, UnauthorizedError
from app.core.logging import configure_logging
from app.main import create_app
from support.accounts import MAX_AGE, MemorySessions
from support.authz import no_admins
from support.keys import DUMMY_KEY
from support.oauth import (
    BASE_URL,
    CLIENT_ID,
    DUMMY_CLIENT_SECRET,
    GITHUB_USER_ID,
    LOGIN_NAME,
    NOW,
)

SettingsFactory = Callable[..., Settings]

ME = "/api/v1/me"
LOGOUT = "/auth/logout"
COOKIE = "codesage_session"
SECURE_COOKIE = "__Host-codesage_session"
CSRF = "X-CSRF-Token"


@pytest.fixture
def sessions() -> MemorySessions:
    return MemorySessions()


@pytest.fixture
def session_app(make_settings: SettingsFactory, sessions: MemorySessions) -> FastAPI:
    app = create_app(make_settings())
    # The gate in front of it (get_session_service) stays the real one.
    app.state.session_service = sessions
    app.state.admin_service = no_admins()
    return app


@pytest.fixture
async def browser(session_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=session_app), base_url=BASE_URL
    ) as client:
        yield client


@pytest.fixture
def token(sessions: MemorySessions, browser: httpx.AsyncClient) -> str:
    """A valid session whose cookie the browser already has."""
    value = sessions.add()
    browser.cookies.set(COOKIE, value)
    return value


def _logs(buffer: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in buffer.getvalue().splitlines()]


# --- GET /api/v1/me ------------------------------------------------------------------


async def test_me_says_who_is_signed_in(browser: httpx.AsyncClient, token: str) -> None:
    response = await browser.get(ME)

    assert response.status_code == 200
    # The whole answer, key by key: nothing else may ever appear in it.
    assert response.json() == {
        "user": {
            "id": 7,
            "github_user_id": GITHUB_USER_ID,
            "login": LOGIN_NAME,
            "name": "Octo Cat",
            "avatar_url": "https://avatars.githubusercontent.com/u/31337?v=4",
        },
        "session": {"expires_at": (NOW + MAX_AGE).isoformat().replace("+00:00", "Z")},
        "csrf_token": csrf_token_for(token),
        # Not synced yet. A time, never a list of repositories.
        "access_synced_at": None,
        # Nobody is an admin unless ADMIN_GITHUB_IDS names them.
        "is_admin": False,
        # Not in the settings of this test.
        "github_app_slug": None,
    }


async def test_me_is_never_stored(browser: httpx.AsyncClient, token: str) -> None:
    response = await browser.get(ME)

    # Personal, and it holds the CSRF token: no cache may keep a copy.
    assert response.headers["cache-control"] == "no-store"
    assert response.headers.get_list("cache-control") == ["no-store"]


async def test_me_never_contains_the_session_token(
    browser: httpx.AsyncClient, token: str
) -> None:
    response = await browser.get(ME)

    assert token not in response.text
    assert token not in str(response.headers)
    # Asking who you are does not hand out or renew a cookie.
    assert "set-cookie" not in response.headers


async def test_me_without_a_session_is_401(browser: httpx.AsyncClient) -> None:
    response = await browser.get(ME)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
    assert response.json()["error"]["message"] == "Not signed in."
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers
    assert "csrf" not in response.text.lower()


async def test_me_with_an_unknown_cookie_is_401(
    browser: httpx.AsyncClient, sessions: MemorySessions
) -> None:
    sessions.add()
    browser.cookies.set(COOKIE, new_session_token())

    response = await browser.get(ME)

    assert response.status_code == 401
    # Same answer as without any cookie: nothing tells the two apart.
    browser.cookies.clear()
    without = (await browser.get(ME)).json()["error"]
    with_unknown = response.json()["error"]
    assert (with_unknown["code"], with_unknown["message"]) == (
        without["code"],
        without["message"],
    )


@pytest.mark.parametrize(
    "send",
    [
        lambda token: {"headers": {"Authorization": f"Bearer {token}"}},
        lambda token: {"headers": {"X-Session": token}},
        lambda token: {"params": {"session": token}},
        lambda token: {"params": {COOKIE: token}},
        lambda token: {"cookies": {"session": token}},
        lambda token: {"cookies": {SECURE_COOKIE: token}},
    ],
)
async def test_session_token_counts_only_in_its_cookie(
    session_app: FastAPI, sessions: MemorySessions, send: Callable[[str], Any]
) -> None:
    token = sessions.add()
    extra = send(token)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=session_app),
        base_url=BASE_URL,
        cookies=extra.pop("cookies", None),
    ) as client:
        response = await client.get(ME, **extra)

    assert response.status_code == 401


async def test_me_answers_503_when_the_session_cannot_be_checked(
    browser: httpx.AsyncClient, token: str, sessions: MemorySessions
) -> None:
    sessions.unavailable = True

    response = await browser.get(ME)

    # Not 401: the frontend must not send the user to the login page
    # because the database blinked.
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_me_can_only_be_read(
    browser: httpx.AsyncClient, token: str, method: str
) -> None:
    response = await browser.request(method, ME)

    assert response.status_code == 405


# --- POST /auth/logout ---------------------------------------------------------------


async def test_logout_ends_the_session_and_removes_the_cookie(
    browser: httpx.AsyncClient, token: str, sessions: MemorySessions
) -> None:
    response = await browser.post(LOGOUT, headers={CSRF: csrf_token_for(token)})

    assert response.status_code == 204
    assert response.content == b""
    assert sessions.signed_out == [token]
    # The cookie is removed with the same attributes it was set with.
    (header,) = response.headers.get_list("set-cookie")
    flags = [part.strip().lower() for part in header.split(";")]
    assert flags[0] == f'{COOKIE}=""'
    assert "max-age=0" in flags
    assert "httponly" in flags
    assert "samesite=lax" in flags
    assert "path=/" in flags
    assert response.headers["cache-control"] == "no-store"
    # And the server side is what counts: the old token opens nothing.
    browser.cookies.set(COOKIE, token)
    assert (await browser.get(ME)).status_code == 401


async def test_logout_from_our_own_page_passes_with_browser_headers(
    browser: httpx.AsyncClient, token: str
) -> None:
    response = await browser.post(
        LOGOUT,
        headers={
            CSRF: csrf_token_for(token),
            "Origin": BASE_URL,
            "Sec-Fetch-Site": "same-origin",
        },
    )

    assert response.status_code == 204


@pytest.mark.parametrize(
    "extra",
    [
        # 1. No token at all.
        {},
        # 2. A wrong one, another session's, the session token itself.
        {"headers": {CSRF: "x" * 43}},
        {"headers": {CSRF: csrf_token_for(new_session_token())}},
        {"headers": {CSRF: "SESSION"}},
        # 3. The right token, but anywhere except the header. Another site
        #    can set a query string or a form field. It cannot set a header.
        {"params": {"csrf_token": "CSRF"}},
        {"params": {CSRF: "CSRF"}},
        {"data": {"csrf_token": "CSRF", CSRF: "CSRF"}},
        {"json": {"csrf_token": "CSRF"}},
        {"headers": {"Cookie-Csrf": "CSRF", "X-XSRF-Token": "CSRF"}},
        # 4. The right token in the right header, from somewhere else.
        {"headers": {CSRF: "CSRF", "Origin": "https://evil.example"}},
        {"headers": {CSRF: "CSRF", "Origin": "null"}},
        {"headers": {CSRF: "CSRF", "Origin": "http://127.0.0.1:8100"}},
        {"headers": {CSRF: "CSRF", "Sec-Fetch-Site": "cross-site"}},
    ],
)
async def test_logout_is_refused_without_proof_it_comes_from_our_page(
    browser: httpx.AsyncClient,
    token: str,
    sessions: MemorySessions,
    extra: dict[str, Any],
) -> None:
    def fill(values: dict[str, str]) -> dict[str, str]:
        swap = {"CSRF": csrf_token_for(token), "SESSION": token}
        return {key: swap.get(value, value) for key, value in values.items()}

    filled: dict[str, Any] = {kind: fill(values) for kind, values in extra.items()}
    response = await browser.post(LOGOUT, **filled)

    assert response.status_code == 403
    error = response.json()["error"]
    assert error["code"] == "csrf_failed"
    # One message for every reason: the answer does not coach an attacker.
    assert error["message"] == "The request could not be verified. Reload the page."
    assert response.headers["cache-control"] == "no-store"
    # Nothing happened: still signed in, cookie untouched.
    assert sessions.signed_out == []
    assert "set-cookie" not in response.headers
    assert (await browser.get(ME)).status_code == 200


async def test_repeated_csrf_or_origin_header_is_refused(
    session_app: FastAPI, sessions: MemorySessions
) -> None:
    token = sessions.add()
    good = csrf_token_for(token)
    for headers in (
        [(CSRF, good), (CSRF, good)],
        [(CSRF, "x" * 43), (CSRF, good)],
        [(CSRF, good), ("Origin", BASE_URL), ("Origin", "https://evil.example")],
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=session_app),
            base_url=BASE_URL,
            cookies={COOKIE: token},
        ) as client:
            response = await client.post(LOGOUT, headers=headers)

        assert response.status_code == 403
    assert sessions.signed_out == []


async def test_logout_without_a_session_is_quietly_done(
    browser: httpx.AsyncClient, sessions: MemorySessions
) -> None:
    response = await browser.post(LOGOUT)

    assert response.status_code == 204
    assert sessions.signed_out == []
    assert "set-cookie" not in response.headers


async def test_forged_logout_cannot_even_delete_the_cookie(
    browser: httpx.AsyncClient, sessions: MemorySessions
) -> None:
    # What a form on another site achieves: a POST that arrives WITHOUT the
    # session cookie (SameSite=Lax keeps it back). If the answer cleared the
    # cookie, any page could sign visitors out. It does not.
    sessions.add()

    response = await browser.post(
        LOGOUT,
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    )

    assert response.status_code == 204
    assert "set-cookie" not in response.headers
    assert sessions.signed_out == []


async def test_logout_with_a_stale_cookie_leaves_other_sessions_alone(
    browser: httpx.AsyncClient, sessions: MemorySessions
) -> None:
    other = sessions.add()
    browser.cookies.set(COOKIE, new_session_token())

    response = await browser.post(LOGOUT)

    assert response.status_code == 204
    assert sessions.signed_out == []
    assert other in sessions.users


@pytest.mark.parametrize("method", ["GET", "HEAD", "PUT", "DELETE"])
async def test_logout_answers_post_only(
    browser: httpx.AsyncClient, token: str, sessions: MemorySessions, method: str
) -> None:
    # A link, an image tag or a prefetch (all GET) cannot sign anybody out.
    response = await browser.request(
        method, LOGOUT, headers={CSRF: csrf_token_for(token)}
    )

    assert response.status_code == 405
    assert sessions.signed_out == []


async def test_refused_request_is_logged_with_the_reason_and_no_token(
    session_app: FastAPI, browser: httpx.AsyncClient, token: str
) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    wrong = "w" * 43

    await browser.post(LOGOUT)
    await browser.post(LOGOUT, headers={CSRF: wrong})
    await browser.post(
        LOGOUT, headers={CSRF: csrf_token_for(token), "Origin": "https://evil.example"}
    )
    await browser.post(
        LOGOUT, headers={CSRF: csrf_token_for(token), "Sec-Fetch-Site": "cross-site"}
    )

    rejected = [event for event in _logs(buffer) if event["event"] == "csrf_rejected"]
    assert [event["reason"] for event in rejected] == [
        "missing",
        "mismatch",
        "origin",
        "fetch_site",
    ]
    assert {event["user_id"] for event in rejected} == {7}
    assert {event["level"] for event in rejected} == {"warning"}
    logged = buffer.getvalue()
    for value in (token, csrf_token_for(token), wrong, "evil.example", LOGIN_NAME):
        assert value not in logged
    assert "[REDACTED]" not in logged


# --- The check lives in the dependency, for every method ------------------------------


def _request(app: FastAPI, method: str, token: str, **headers: str) -> Request:
    raw = [(b"cookie", f"{COOKIE}={token}".encode())]
    raw += [(name.lower().encode(), value.encode()) for name, value in headers.items()]
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/anything",
            "query_string": b"",
            "headers": raw,
            "app": app,
        }
    )


@pytest.mark.parametrize(
    "method", ["POST", "PUT", "PATCH", "DELETE", "PROPFIND", "post"]
)
async def test_every_changing_method_needs_the_token(
    session_app: FastAPI, sessions: MemorySessions, method: str
) -> None:
    token = sessions.add()
    cookie = SessionCookie(name=COOKIE, secure=False)

    with pytest.raises(CsrfFailedError):
        await get_optional_user(_request(session_app, method, token), sessions, cookie)  # type: ignore[arg-type]

    passed = await get_optional_user(
        _request(session_app, method, token, **{CSRF: csrf_token_for(token)}),
        sessions,  # type: ignore[arg-type]
        cookie,
    )
    assert passed is not None
    assert passed.user_id == 7


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
async def test_reading_needs_no_token(
    session_app: FastAPI, sessions: MemorySessions, method: str
) -> None:
    token = sessions.add()
    cookie = SessionCookie(name=COOKIE, secure=False)

    user = await get_optional_user(
        _request(session_app, method, token),
        sessions,  # type: ignore[arg-type]
        cookie,
    )

    assert user is not None


async def test_current_user_is_401_without_a_user() -> None:
    with pytest.raises(UnauthorizedError):
        await get_current_user(None)


def _depends_on(route: APIRoute, target: Callable[..., Any]) -> bool:
    pending = list(route.dependant.dependencies)
    while pending:
        dependant = pending.pop()
        if dependant.call is target:
            return True
        pending.extend(dependant.dependencies)
    return False


def _all_routes() -> dict[str, list[APIRoute]]:
    """Every route of every module in ``app/api/routes``, by path. One
    path can have several routes (one per method)."""
    found: dict[str, list[APIRoute]] = {}
    for module in pkgutil.iter_modules(route_modules.__path__):
        router = importlib.import_module(f"app.api.routes.{module.name}").router
        for route in router.routes:
            assert isinstance(route, APIRoute)
            found.setdefault(route.path, []).append(route)
    return found


def test_no_changing_route_can_skip_the_check(make_settings: SettingsFactory) -> None:
    routes = _all_routes()
    # Nothing is overlooked: these are all the paths the app serves.
    served = set(create_app(make_settings(app_env="local")).openapi()["paths"])
    # One route is left out of the API description on purpose: the admin
    # catch-all, which answers 404 for everything under /admin.
    hidden = {
        path
        for path, found in routes.items()
        if not all(route.include_in_schema for route in found)
    }
    assert hidden == {"/admin/{rest:path}"}
    assert {path.removeprefix("/api/v1") for path in served} == set(routes) - hidden
    # Every route with a changing method, one by one: a path with a
    # reading and a changing route has both looked at.
    changing = [
        (path, route)
        for path, found in routes.items()
        for route in found
        if set(route.methods or ()) - {"GET", "HEAD", "OPTIONS"}
    ]

    unchecked = {
        path for path, route in changing if not _depends_on(route, get_optional_user)
    }

    # The webhook has no browser and no cookie: GitHub signs its body, and
    # that signature is its proof. Every other route that can change
    # something resolves the user through the dependency with the check.
    assert unchecked == {"/webhooks/github"}
    # The admin catch-all takes every method (it answers 404 to all of
    # them); it is behind the same check, as the line above shows.
    assert sorted(
        (path, method)
        for path, route in changing
        for method in sorted(set(route.methods or ()) - {"GET", "HEAD", "OPTIONS"})
        if path != "/admin/{rest:path}"
    ) == [
        # What administrators change. Behind the gate for them as well.
        ("/admin/accounts/{account_id}/budget", "PUT"),
        ("/admin/accounts/{account_id}/quota", "PUT"),
        ("/admin/budget/day", "PUT"),
        ("/admin/budget/month", "PUT"),
        ("/admin/emergency-stop", "POST"),
        ("/admin/emergency-stop/lift", "POST"),
        ("/admin/repositories/{repository_id}/sandbox-approval", "PUT"),
        ("/admin/switches/ai", "PUT"),
        ("/admin/switches/sandbox", "PUT"),
        ("/admin/switches/signups", "PUT"),
        ("/auth/logout", "POST"),
        # Giving and withdrawing a repository's consent (Phase 3.2).
        ("/repos/{repo_id}/consent", "DELETE"),
        ("/repos/{repo_id}/consent", "POST"),
        ("/repos/{repo_id}/reviews", "PUT"),
        ("/repos/{repo_id}/runs/{run_id}/rerun", "POST"),
        ("/webhooks/github", "POST"),
    ]
    assert "/admin/{rest:path}" in {path for path, _ in changing}
    # And reading goes through the same dependency: "who am I", and a
    # repository's consent.
    for path in ("/me", "/repos/{repo_id}/consent", "/consent-text"):
        assert all(_depends_on(r, get_optional_user) for r in routes[path]), path


def test_only_one_place_reads_the_session_cookie() -> None:
    source_dir = Path(deps.__file__).resolve().parents[1]
    readers = [
        path.relative_to(source_dir).as_posix()
        for path in source_dir.rglob("*.py")
        if ".authenticate(" in path.read_text(encoding="utf-8")
    ]

    # A second place that turns a cookie into a user would be a second
    # place that can forget the CSRF check.
    assert readers == ["api/deps.py"]


# --- Where sessions do not exist ------------------------------------------------------


async def _answers(app: FastAPI, base_url: str, token: str) -> list[httpx.Response]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=base_url,
        cookies={COOKIE: token, SECURE_COOKIE: token},
    ) as client:
        return [
            await client.get(ME),
            await client.post(LOGOUT, headers={CSRF: csrf_token_for(token)}),
        ]


async def test_me_and_logout_do_not_exist_in_production(
    make_settings: SettingsFactory, app_key_file: Path, sessions: MemorySessions
) -> None:
    app = create_app(
        make_settings(
            app_env="production",
            github_app_client_id=CLIENT_ID,
            github_app_private_key_path=app_key_file,
            github_app_client_secret=DUMMY_CLIENT_SECRET,
            github_webhook_secret="w" * 32,
            app_base_url="https://codesage.example",
            token_encryption_keys=DUMMY_KEY,
        )
    )
    app.state.session_service = sessions
    app.state.admin_service = no_admins()
    token = sessions.add()

    for response in await _answers(app, "https://codesage.example", token):
        # Exactly like a path that does not exist, even with a valid session.
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"
        assert "set-cookie" not in response.headers
    # The cookie was not even looked up.
    assert sessions.asked == []
    assert sessions.signed_out == []


async def test_me_and_logout_do_not_exist_for_a_public_address(
    make_settings: SettingsFactory, sessions: MemorySessions
) -> None:
    app = create_app(make_settings(app_base_url="https://codesage.example"))
    app.state.session_service = sessions
    app.state.admin_service = no_admins()
    token = sessions.add()

    for response in await _answers(app, "https://codesage.example", token):
        assert response.status_code == 404
    assert sessions.asked == []


async def test_over_https_only_the_host_bound_secure_cookie_counts(
    make_settings: SettingsFactory, sessions: MemorySessions
) -> None:
    base = "https://localhost:5174"
    app = create_app(make_settings(app_base_url=base))
    app.state.session_service = sessions
    app.state.admin_service = no_admins()
    token = sessions.add()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url=base, cookies={COOKIE: token}
    ) as plain:
        # A cookie under the plain name could have been planted by a
        # sibling subdomain or over http. It is not read.
        assert (await plain.get(ME)).status_code == 401
    async with httpx.AsyncClient(
        transport=transport, base_url=base, cookies={SECURE_COOKIE: token}
    ) as secure:
        assert (await secure.get(ME)).status_code == 200
        response = await secure.post(
            LOGOUT, headers={CSRF: csrf_token_for(token), "Origin": base}
        )

    assert response.status_code == 204
    (header,) = response.headers.get_list("set-cookie")
    flags = [part.strip().lower() for part in header.split(";")]
    assert flags[0] == f'{SECURE_COOKIE.lower()}=""'
    assert "secure" in flags
    assert "httponly" in flags
    assert "path=/" in flags
    assert not [flag for flag in flags if flag.startswith("domain")]
