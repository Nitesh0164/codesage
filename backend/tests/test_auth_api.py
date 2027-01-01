"""The two sign-in routes over HTTP: redirects, the cookie, the gates.

GitHub is mocked. The first part uses an in-memory state store; the last
part runs the whole flow through the real test Redis.
"""

import io
from collections.abc import AsyncIterator, Callable
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from pydantic import SecretStr
from redis.asyncio import Redis

from app.api.deps import get_login_service
from app.auth.state_store import KEY_PREFIX, OAuthStateStore
from app.core.config import Settings
from app.core.logging import configure_logging
from app.github.oauth import GitHubOAuthClient
from app.main import create_app
from app.services.login import GitHubLoginService, SignupsClosedError
from support.keys import DUMMY_KEY
from support.oauth import (
    BASE_URL,
    CALLBACK_URL,
    CLIENT_ID,
    DUMMY_CLIENT_SECRET,
    DUMMY_CODE,
    DUMMY_SESSION,
    GITHUB_USER_ID,
    LEAK_VALUES,
    LOGIN_NAME,
    MemoryCompletion,
    MemoryStateStore,
    mock_exchange,
    mock_user,
    query_of,
)

SettingsFactory = Callable[..., Settings]

LOGIN = "/auth/github/login"
CALLBACK = "/auth/github/callback"
COOKIE = "codesage_oauth"
SECURE_COOKIE = "__Host-codesage_oauth"
SESSION_COOKIE = "codesage_session"


def _service(
    states: Any,
    base_url: str = BASE_URL,
    completion: MemoryCompletion | None = None,
) -> GitHubLoginService:
    return GitHubLoginService(
        client_id=CLIENT_ID,
        base_url=base_url,
        callback_url=f"{base_url}{CALLBACK}",
        states=states,
        oauth=GitHubOAuthClient(CLIENT_ID, SecretStr(DUMMY_CLIENT_SECRET)),
        # Stands in for "write the user and the session to the database".
        # The real step is tested in test_session_flow.py.
        complete=completion or MemoryCompletion(),
    )


@pytest.fixture
def states() -> MemoryStateStore:
    return MemoryStateStore()


@pytest.fixture
def completion() -> MemoryCompletion:
    return MemoryCompletion()


@pytest.fixture
def auth_app(
    make_settings: SettingsFactory,
    states: MemoryStateStore,
    completion: MemoryCompletion,
) -> FastAPI:
    app = create_app(make_settings())
    app.dependency_overrides[get_login_service] = lambda: _service(
        states, completion=completion
    )
    return app


@pytest.fixture
async def browser(auth_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """A client that keeps cookies and does not follow redirects, addressed
    the way the browser reaches the app in development."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url=BASE_URL
    ) as client:
        yield client


def _header(response: httpx.Response, name: str) -> str:
    """The one Set-Cookie header of the response that is about ``name``."""
    (header,) = [
        header
        for header in response.headers.get_list("set-cookie")
        if header.startswith(f"{name}=")
    ]
    return header


def _set_cookie(response: httpx.Response, name: str = COOKIE) -> SimpleCookie:
    cookie = SimpleCookie()
    cookie.load(_header(response, name))
    return cookie


def _flags(response: httpx.Response, name: str = COOKIE) -> list[str]:
    return [part.strip().lower() for part in _header(response, name).split(";")[1:]]


# --- Login ---------------------------------------------------------------------


async def test_login_redirects_to_github(
    browser: httpx.AsyncClient, states: MemoryStateStore
) -> None:
    response = await browser.get(LOGIN, params={"next": "/repos/7"})

    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith("https://github.com/login/oauth/authorize?")
    assert query_of(location)["state"] == states.issued[0].state
    assert query_of(location)["redirect_uri"] == CALLBACK_URL
    assert response.content == b""


async def test_login_sets_a_short_lived_httponly_cookie(
    browser: httpx.AsyncClient, states: MemoryStateStore
) -> None:
    response = await browser.get(LOGIN)

    cookie = _set_cookie(response)
    assert list(cookie) == [COOKIE]
    assert cookie[COOKIE].value == states.issued[0].browser_nonce
    flags = _flags(response)
    # No script can read it.
    assert "httponly" in flags
    # Sent on the navigation back from github.com, not on embedded requests.
    assert "samesite=lax" in flags
    # Gone after ten minutes, like the state.
    assert "max-age=600" in flags
    assert "path=/" in flags
    # Bound to this exact host: no Domain attribute.
    assert not [flag for flag in flags if flag.startswith("domain")]
    # Plain http on this machine: a Secure cookie would not be stored.
    assert "secure" not in flags


async def test_cookie_value_is_not_the_state(
    browser: httpx.AsyncClient, states: MemoryStateStore
) -> None:
    response = await browser.get(LOGIN)

    issued = states.issued[0]
    # Two different secrets travel two different ways.
    assert issued.browser_nonce not in response.headers["location"]
    assert issued.state not in response.headers["set-cookie"]
    assert issued.code_verifier not in str(response.headers)


@pytest.mark.parametrize("path", [LOGIN, CALLBACK])
async def test_answers_are_never_stored_and_leak_no_referrer(
    browser: httpx.AsyncClient, path: str
) -> None:
    response = await browser.get(path)

    assert response.status_code == 302
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize(
    "bad_next",
    [
        "https://evil.example",
        "//evil.example",
        "/\\evil.example",
        "/%2F%2Fevil.example",
        "/%5Cevil.example",
        "/a%0D%0ALocation:%20https://evil.example",
        "/a\tb",
        "x" * 5000,
    ],
)
async def test_bad_next_is_not_an_error_and_never_reaches_github(
    browser: httpx.AsyncClient, states: MemoryStateStore, bad_next: str
) -> None:
    response = await browser.get(LOGIN, params={"next": bad_next})

    assert response.status_code == 302
    assert "evil" not in response.headers["location"]
    (_, pending) = states.entries[states.issued[0].state]
    assert pending.next_path == "/"


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
@pytest.mark.parametrize("path", [LOGIN, CALLBACK])
async def test_routes_answer_get_only(
    browser: httpx.AsyncClient, states: MemoryStateStore, method: str, path: str
) -> None:
    response = await browser.request(method, path)

    assert response.status_code == 405
    assert states.issued == []


# --- Callback ------------------------------------------------------------------


async def _sign_in(browser: httpx.AsyncClient, next_path: str | None = None) -> str:
    """Run the login half and return the state GitHub would send back."""
    params = {} if next_path is None else {"next": next_path}
    response = await browser.get(LOGIN, params=params)
    return query_of(response.headers["location"])["state"]


async def test_callback_finishes_the_sign_in_and_returns_to_the_wanted_page(
    browser: httpx.AsyncClient, http_mock: respx.MockRouter
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    state = await _sign_in(browser, "/repos/7?tab=runs")

    response = await browser.get(CALLBACK, params={"code": DUMMY_CODE, "state": state})

    assert response.status_code == 302
    assert response.headers["location"] == f"{BASE_URL}/repos/7?tab=runs"
    assert response.content == b""


async def test_callback_removes_the_cookie(
    browser: httpx.AsyncClient, http_mock: respx.MockRouter
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    state = await _sign_in(browser)
    assert COOKIE in browser.cookies

    response = await browser.get(CALLBACK, params={"code": DUMMY_CODE, "state": state})

    cookie = _set_cookie(response)
    assert cookie[COOKIE].value == ""
    assert "max-age=0" in _flags(response)
    assert "httponly" in _flags(response)
    assert COOKIE not in browser.cookies


async def test_callback_sets_the_session_cookie(
    browser: httpx.AsyncClient,
    completion: MemoryCompletion,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    state = await _sign_in(browser)

    response = await browser.get(CALLBACK, params={"code": DUMMY_CODE, "state": state})

    # Two cookie headers: the sign-in cookie goes, the session cookie comes.
    assert len(response.headers.get_list("set-cookie")) == 2
    assert _set_cookie(response, SESSION_COOKIE)[SESSION_COOKIE].value == DUMMY_SESSION
    flags = _flags(response, SESSION_COOKIE)
    # No script can read the session token.
    assert "httponly" in flags
    assert "samesite=lax" in flags
    assert "path=/" in flags
    # As long as the session lasts, as the completion step said.
    assert "max-age=3600" in flags
    assert not [flag for flag in flags if flag.startswith("domain")]
    # Plain http on this machine. Over https it is Secure (see below).
    assert "secure" not in flags
    assert dict(browser.cookies) == {SESSION_COOKIE: DUMMY_SESSION}
    ((user, _, previous),) = completion.calls
    assert (user.id, previous) == (GITHUB_USER_ID, None)


async def test_callback_hands_over_the_session_the_browser_already_had(
    browser: httpx.AsyncClient,
    completion: MemoryCompletion,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    browser.cookies.set(SESSION_COOKIE, "the-session-from-before")
    state = await _sign_in(browser)

    await browser.get(CALLBACK, params={"code": DUMMY_CODE, "state": state})

    # So that it can be ended: a new sign-in never leaves the old session valid.
    assert completion.calls[0][2] == "the-session-from-before"


async def test_callback_answer_carries_no_data(
    browser: httpx.AsyncClient, http_mock: respx.MockRouter
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    state = await _sign_in(browser)

    response = await browser.get(CALLBACK, params={"code": DUMMY_CODE, "state": state})

    # The session token is in the HttpOnly cookie and nowhere else: not in
    # the address the browser is sent to, not in a body.
    assert response.content == b""
    assert DUMMY_SESSION not in response.headers["location"]
    everything = str(response.headers) + response.text
    for value in (*LEAK_VALUES, LOGIN_NAME, str(GITHUB_USER_ID)):
        assert value not in everything


@pytest.mark.parametrize(
    "params",
    [
        {"code": DUMMY_CODE, "state": "x" * 43},
        {"error": "access_denied"},
        {},
    ],
)
async def test_failed_callback_sets_no_session_cookie(
    browser: httpx.AsyncClient,
    completion: MemoryCompletion,
    http_mock: respx.MockRouter,
    params: dict[str, str],
) -> None:
    mock_exchange(http_mock)
    await _sign_in(browser)

    response = await browser.get(CALLBACK, params=params)

    assert "/login?error=" in response.headers["location"]
    assert SESSION_COOKIE not in response.headers.get("set-cookie", "")
    assert SESSION_COOKIE not in browser.cookies
    assert completion.calls == []


async def test_sign_in_that_cannot_be_stored_sets_no_session_cookie(
    browser: httpx.AsyncClient,
    completion: MemoryCompletion,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    completion.fail = ConnectionError("database down")
    state = await _sign_in(browser)

    response = await browser.get(CALLBACK, params={"code": DUMMY_CODE, "state": state})

    assert response.headers["location"] == f"{BASE_URL}/login?error=unavailable"
    assert SESSION_COOKIE not in response.headers.get("set-cookie", "")


async def test_somebody_new_is_told_that_it_is_closed(
    browser: httpx.AsyncClient,
    completion: MemoryCompletion,
    http_mock: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO", "json")
    mock_exchange(http_mock)
    mock_user(http_mock)
    completion.fail = SignupsClosedError()
    state = await _sign_in(browser)
    capsys.readouterr()

    response = await browser.get(CALLBACK, params={"code": DUMMY_CODE, "state": state})

    assert response.status_code == 302
    assert response.headers["location"] == f"{BASE_URL}/login?error=signups_closed"
    assert SESSION_COOKIE not in response.headers.get("set-cookie", "")
    logged = capsys.readouterr().out
    assert '"outcome": "signups_closed"' in logged
    # Nothing is kept about somebody who was sent away.
    assert str(GITHUB_USER_ID) not in logged


async def test_callback_without_the_cookie_is_refused(
    auth_app: FastAPI, browser: httpx.AsyncClient, http_mock: respx.MockRouter
) -> None:
    exchange = mock_exchange(http_mock)
    state = await _sign_in(browser)

    # Another browser: the victim of a forged link has no such cookie.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url=BASE_URL
    ) as other:
        response = await other.get(
            CALLBACK, params={"code": DUMMY_CODE, "state": state}
        )

    assert response.headers["location"] == f"{BASE_URL}/login?error=state_invalid"
    assert exchange.call_count == 0


async def test_callback_with_another_sign_ins_state_is_refused(
    auth_app: FastAPI, browser: httpx.AsyncClient, http_mock: respx.MockRouter
) -> None:
    exchange = mock_exchange(http_mock)
    await _sign_in(browser)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url=BASE_URL
    ) as attacker:
        attackers_state = await _sign_in(attacker)

    # Login CSRF: the attacker's finished link, opened in the victim's browser.
    response = await browser.get(
        CALLBACK, params={"code": DUMMY_CODE, "state": attackers_state}
    )

    assert response.headers["location"] == f"{BASE_URL}/login?error=state_invalid"
    assert exchange.call_count == 0


async def test_callback_link_works_once(
    browser: httpx.AsyncClient, http_mock: respx.MockRouter
) -> None:
    exchange = mock_exchange(http_mock)
    mock_user(http_mock)
    state = await _sign_in(browser)
    cookie = browser.cookies[COOKIE]
    link = {"code": DUMMY_CODE, "state": state}

    first = await browser.get(CALLBACK, params=link)
    # Replayed with the original cookie put back.
    browser.cookies.set(COOKIE, cookie)
    second = await browser.get(CALLBACK, params=link)

    assert first.headers["location"] == f"{BASE_URL}/"
    assert second.headers["location"] == f"{BASE_URL}/login?error=state_invalid"
    assert exchange.call_count == 1


async def test_cancel_at_github_ends_on_the_login_page(
    browser: httpx.AsyncClient,
) -> None:
    state = await _sign_in(browser, "/repos/7")

    response = await browser.get(
        CALLBACK,
        params={
            "error": "access_denied",
            "error_description": "<b>The user has denied access</b>",
            "error_uri": "https://evil.example",
            "state": state,
        },
    )

    location = response.headers["location"]
    assert location == f"{BASE_URL}/login?error=access_denied"
    # Nothing the query said is passed on.
    assert "denied access" not in location + response.text


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"code": DUMMY_CODE},
        {"state": "s" * 43},
        {"code": DUMMY_CODE, "state": "x" * 5000},
        {"code": DUMMY_CODE, "state": "../../etc"},
        {"error": "access_denied"},
    ],
)
async def test_callback_out_of_nowhere_is_a_plain_redirect(
    browser: httpx.AsyncClient, http_mock: respx.MockRouter, params: dict[str, str]
) -> None:
    exchange = mock_exchange(http_mock)

    response = await browser.get(CALLBACK, params=params)

    assert response.status_code == 302
    assert response.headers["location"] == f"{BASE_URL}/login?error=state_invalid"
    assert exchange.call_count == 0


async def test_redirects_ignore_the_host_header(
    browser: httpx.AsyncClient, http_mock: respx.MockRouter
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    forged = {"host": "evil.example", "x-forwarded-host": "evil.example"}

    login = await browser.get(LOGIN, headers=forged)
    state = query_of(login.headers["location"])["state"]
    callback = await browser.get(
        CALLBACK, params={"code": DUMMY_CODE, "state": state}, headers=forged
    )

    # Both addresses come from the settings, whatever the request claims.
    assert query_of(login.headers["location"])["redirect_uri"] == CALLBACK_URL
    assert callback.headers["location"] == f"{BASE_URL}/"


async def test_request_log_has_paths_without_code_or_state(
    auth_app: FastAPI,
    browser: httpx.AsyncClient,
    states: MemoryStateStore,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    state = await _sign_in(browser, "/repos/7")

    await browser.get(CALLBACK, params={"code": DUMMY_CODE, "state": state})

    logged = buffer.getvalue()
    assert '"path": "/auth/github/callback"' in logged
    assert '"github_login_verified"' in logged
    issued = states.issued[0]
    for value in (*LEAK_VALUES, issued.state, issued.browser_nonce, LOGIN_NAME):
        assert value not in logged
    assert issued.code_verifier not in logged


# --- Where sign-in is switched off -------------------------------------------------


async def _get(app: FastAPI, path: str) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL
    ) as client:
        return await client.get(path)


@pytest.mark.parametrize("path", [LOGIN, CALLBACK])
async def test_unconfigured_sign_in_answers_503(
    make_settings: SettingsFactory, path: str
) -> None:
    app = create_app(make_settings())

    response = await _get(app, path)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "service_unavailable"
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize("path", [LOGIN, CALLBACK])
async def test_sign_in_does_not_exist_in_production(
    make_settings: SettingsFactory, app_key_file: Path, path: str
) -> None:
    settings = make_settings(
        app_env="production",
        github_app_client_id=CLIENT_ID,
        github_app_private_key_path=app_key_file,
        github_app_client_secret=DUMMY_CLIENT_SECRET,
        github_webhook_secret="w" * 32,
        app_base_url="https://codesage.example",
        token_encryption_keys=DUMMY_KEY,
    )
    app = create_app(settings)
    # Even a fully built service must not be reachable.
    app.state.login_service = _service(MemoryStateStore(), "https://codesage.example")

    response = await _get(app, path)

    # Exactly like a path that does not exist. See sign_in_allowed_here.
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert "set-cookie" not in response.headers
    assert "location" not in response.headers


@pytest.mark.parametrize("path", [LOGIN, CALLBACK])
async def test_sign_in_does_not_exist_for_a_public_address(
    make_settings: SettingsFactory, path: str
) -> None:
    # Not production, but an address that is not this machine.
    app = create_app(make_settings(app_base_url="https://codesage.example"))
    app.state.login_service = _service(MemoryStateStore(), "https://codesage.example")

    assert (await _get(app, path)).status_code == 404


async def test_cookie_is_secure_and_host_bound_over_https(
    make_settings: SettingsFactory, states: MemoryStateStore
) -> None:
    # https on this machine (for example behind a local TLS proxy).
    base = "https://localhost:5174"
    app = create_app(make_settings(app_base_url=base))
    app.dependency_overrides[get_login_service] = lambda: _service(states, base)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=base
    ) as client:
        response = await client.get(LOGIN)

    cookie = _set_cookie(response, SECURE_COOKIE)
    assert list(cookie) == [SECURE_COOKIE]
    flags = _flags(response, SECURE_COOKIE)
    assert "secure" in flags
    assert "httponly" in flags
    # What the __Host- prefix requires: Path=/ and no Domain.
    assert "path=/" in flags
    assert not [flag for flag in flags if flag.startswith("domain")]


# --- The whole flow through the real test Redis -----------------------------------


@pytest.fixture
async def real_browser(
    make_settings: SettingsFactory, redis_client: Redis
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(make_settings())
    service = _service(OAuthStateStore(redis_client))
    app.dependency_overrides[get_login_service] = lambda: service
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL
    ) as client:
        yield client


async def test_full_sign_in_leaves_nothing_behind_in_redis(
    real_browser: httpx.AsyncClient,
    redis_client: Redis,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    state = await _sign_in(real_browser, "/repos/7")
    assert len(await redis_client.keys(f"{KEY_PREFIX}:*")) == 1

    response = await real_browser.get(
        CALLBACK, params={"code": DUMMY_CODE, "state": state}
    )

    assert response.headers["location"] == f"{BASE_URL}/repos/7"
    # No state, no session, no token: Redis is empty again.
    assert await redis_client.keys("*") == []


async def test_replayed_callback_is_refused_by_redis(
    real_browser: httpx.AsyncClient, redis_client: Redis, http_mock: respx.MockRouter
) -> None:
    exchange = mock_exchange(http_mock)
    mock_user(http_mock)
    state = await _sign_in(real_browser)
    cookie = real_browser.cookies[COOKIE]
    link = {"code": DUMMY_CODE, "state": state}

    await real_browser.get(CALLBACK, params=link)
    real_browser.cookies.set(COOKIE, cookie)
    replay = await real_browser.get(CALLBACK, params=link)

    assert replay.headers["location"] == f"{BASE_URL}/login?error=state_invalid"
    assert exchange.call_count == 1


async def test_expired_state_is_refused_by_redis(
    real_browser: httpx.AsyncClient, redis_client: Redis, http_mock: respx.MockRouter
) -> None:
    exchange = mock_exchange(http_mock)
    state = await _sign_in(real_browser)
    (key,) = await redis_client.keys(f"{KEY_PREFIX}:*")
    await redis_client.delete(key)  # what Redis does after ten minutes

    response = await real_browser.get(
        CALLBACK, params={"code": DUMMY_CODE, "state": state}
    )

    assert response.headers["location"] == f"{BASE_URL}/login?error=state_invalid"
    assert exchange.call_count == 0
