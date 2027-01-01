"""Sign-in to sign-out through the real app, the real test PostgreSQL and
the real test Redis. Only GitHub is mocked.

The app is started the way uvicorn starts it (its lifespan runs), so the
services are the ones ``app.main`` builds from the settings.
"""

import io
import json
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import text

from app.api.rate_limits import KEY_PREFIX
from app.auth.session_tokens import csrf_token_for, session_token_hash
from app.auth.token_cipher import TokenCipher
from app.core.config import Settings
from app.core.logging import configure_logging
from app.jobs.sessions import SESSIONS, purge_ended_sessions
from app.main import create_app
from app.services.accounts import LoginRecorder
from app.services.credentials import UserCredentialService
from app.services.login import GitHubLoginService
from app.services.sessions import SessionService
from support.accounts import (
    IDLE,
    SessionFactory,
    active_sessions,
    all_credentials,
    all_sessions,
    all_users,
    database_dump,
)
from support.database import TEST_DB_SETTINGS
from support.keys import DUMMY_KEY
from support.oauth import (
    BASE_URL,
    CLIENT_ID,
    DUMMY_ACCESS,
    DUMMY_CLIENT_SECRET,
    DUMMY_CODE,
    DUMMY_REFRESH,
    GITHUB_USER_ID,
    LEAK_VALUES,
    LOGIN_NAME,
    mock_exchange,
    mock_user,
    query_of,
    user_answer,
)
from support.redis import TEST_REDIS_SETTINGS

SettingsFactory = Callable[..., Settings]

LOGIN = "/auth/github/login"
CALLBACK = "/auth/github/callback"
ME = "/api/v1/me"
LOGOUT = "/auth/logout"
COOKIE = "codesage_session"
CSRF = "X-CSRF-Token"


@pytest.fixture
async def running_app(
    make_settings: SettingsFactory,
    app_key_file: Path,
    committing_sessions: SessionFactory,
    redis_client: Redis,
) -> AsyncIterator[FastAPI]:
    app = create_app(
        make_settings(
            **TEST_DB_SETTINGS,
            **TEST_REDIS_SETTINGS,
            github_app_client_id=CLIENT_ID,
            github_app_private_key_path=app_key_file,
            github_app_client_secret=DUMMY_CLIENT_SECRET,
            token_encryption_keys=DUMMY_KEY,
        )
    )
    async with app.router.lifespan_context(app):
        yield app


@pytest.fixture
def logs(running_app: FastAPI) -> io.StringIO:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    return buffer


def _browser(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


@pytest.fixture
async def browser(running_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with _browser(running_app) as client:
        yield client


async def _sign_in(browser: httpx.AsyncClient, next_path: str = "/") -> httpx.Response:
    start = await browser.get(LOGIN, params={"next": next_path})
    state = query_of(start.headers["location"])["state"]
    return await browser.get(CALLBACK, params={"code": DUMMY_CODE, "state": state})


async def _logout(browser: httpx.AsyncClient) -> httpx.Response:
    me = (await browser.get(ME)).json()
    return await browser.post(
        LOGOUT, headers={CSRF: me["csrf_token"], "Origin": BASE_URL}
    )


# --- The whole way ------------------------------------------------------------------


async def test_app_builds_the_real_services(running_app: FastAPI) -> None:
    login = running_app.state.login_service

    assert isinstance(login, GitHubLoginService)
    assert isinstance(login._complete, LoginRecorder)
    assert isinstance(running_app.state.session_service, SessionService)
    assert running_app.state.session_service._idle == IDLE


async def test_sign_in_me_sign_out(
    browser: httpx.AsyncClient,
    committing_sessions: SessionFactory,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)

    # 1. Nobody is signed in.
    assert (await browser.get(ME)).status_code == 401

    # 2. Sign in: GitHub confirms, the browser gets a session cookie.
    callback = await _sign_in(browser, "/repos/7")
    assert callback.status_code == 302
    assert callback.headers["location"] == f"{BASE_URL}/repos/7"
    token = browser.cookies[COOKIE]

    # 3. The database has the user, the encrypted tokens and the session.
    (user,) = await all_users(committing_sessions)
    assert (user.github_user_id, user.github_login) == (GITHUB_USER_ID, LOGIN_NAME)
    (credential,) = await all_credentials(committing_sessions)
    assert credential.user_id == user.id
    (session,) = await all_sessions(committing_sessions)
    assert session.token_sha256 == session_token_hash(token)
    assert session.revoked_at is None

    # 4. /me says who that is.
    me = await browser.get(ME)
    assert me.status_code == 200
    assert me.headers["cache-control"] == "no-store"
    body = me.json()
    assert body["user"] == {
        "id": user.id,
        "github_user_id": GITHUB_USER_ID,
        "login": LOGIN_NAME,
        "name": "Octo Cat",
        "avatar_url": "https://avatars.githubusercontent.com/u/31337?v=4",
    }
    assert body["csrf_token"] == csrf_token_for(token)
    assert set(body) == {
        "user",
        "session",
        "csrf_token",
        "access_synced_at",
        "is_admin",
        # The public name of the App, for the link to install it.
        "github_app_slug",
    }

    # 5. Sign out without the CSRF token: refused, still signed in.
    assert (await browser.post(LOGOUT)).status_code == 403
    assert (await browser.get(ME)).status_code == 200

    # 6. Sign out properly.
    logout = await browser.post(LOGOUT, headers={CSRF: body["csrf_token"]})
    assert logout.status_code == 204
    assert COOKIE not in browser.cookies

    # 7. The session is over on the server: the old cookie opens nothing.
    (session,) = await all_sessions(committing_sessions)
    assert session.revoked_at is not None
    browser.cookies.set(COOKIE, token)
    assert (await browser.get(ME)).status_code == 401
    # 8. The user and the stored tokens are still there (for the sync).
    assert len(await all_users(committing_sessions)) == 1
    assert len(await all_credentials(committing_sessions)) == 1


async def test_no_secret_in_database_redis_answers_or_logs(
    browser: httpx.AsyncClient,
    committing_sessions: SessionFactory,
    redis_client: Redis,
    http_mock: respx.MockRouter,
    logs: io.StringIO,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)

    callback = await _sign_in(browser)
    token = browser.cookies[COOKIE]
    me = await browser.get(ME)
    logout = await _logout(browser)

    secrets = (*LEAK_VALUES, token, DUMMY_KEY)
    # The database: ciphertext and hashes only.
    dump = await database_dump(committing_sessions)
    for secret in secrets:
        assert secret not in dump
    # Redis: the sign-in state is used up, and sessions never go there.
    # What the sign-in left is the queued access sync: a job that names our
    # numeric user id and nothing else.
    keys = await redis_client.keys("*")
    assert [key for key in keys if "auth" in key] == []
    # And how often somebody asked: numbers, under keys that name nobody.
    counts = [key for key in keys if key.startswith(f"{KEY_PREFIX}:")]
    for key in counts:
        assert (await redis_client.get(key)).isdecimal()
        assert "127.0.0.1" not in key
        for secret in (*secrets, LOGIN_NAME):
            assert secret not in key
    assert sorted(set(keys) - set(counts)) == ["arq:job:access-sync:1", "arq:queue"]
    queued = await redis_client.get("arq:job:access-sync:1")
    assert json.loads(queued)["a"] == [1]
    for secret in (*secrets, LOGIN_NAME, "Octo Cat"):
        assert secret not in queued
    # The answers: the session token appears once, in its Set-Cookie header.
    for response in (callback, me, logout):
        for secret in (*LEAK_VALUES, DUMMY_KEY):
            assert secret not in response.text
            assert secret not in str(response.headers)
    assert token not in callback.text
    assert token not in me.text
    assert token not in str(me.headers)
    assert str(callback.headers).count(token) == 1
    # The log.
    logged = logs.getvalue()
    for secret in (*secrets, csrf_token_for(token), LOGIN_NAME, "Octo Cat"):
        assert secret not in logged
    events = [json.loads(line)["event"] for line in logged.splitlines()]
    assert "user_signed_in" in events
    assert "user_signed_out" in events


async def test_stored_tokens_are_the_ones_github_issued(
    running_app: FastAPI,
    browser: httpx.AsyncClient,
    committing_sessions: SessionFactory,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    await _sign_in(browser)
    (user,) = await all_users(committing_sessions)

    tokens = await UserCredentialService(
        committing_sessions, TokenCipher([DUMMY_KEY])
    ).load(user.id)

    assert tokens is not None
    assert tokens.access_token.get_secret_value() == DUMMY_ACCESS
    assert tokens.refresh_token is not None
    assert tokens.refresh_token.get_secret_value() == DUMMY_REFRESH


# --- More than one session ------------------------------------------------------------


async def test_signing_in_again_in_the_same_browser_replaces_the_session(
    browser: httpx.AsyncClient,
    committing_sessions: SessionFactory,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    await _sign_in(browser)
    first = browser.cookies[COOKIE]

    await _sign_in(browser)
    second = browser.cookies[COOKIE]

    # A new token after every sign-in; the old one is over.
    assert second != first
    old, new = await all_sessions(committing_sessions)
    assert old.revoked_at is not None
    assert new.revoked_at is None
    assert (await browser.get(ME)).status_code == 200
    browser.cookies.set(COOKIE, first)
    assert (await browser.get(ME)).status_code == 401


async def test_two_browsers_are_two_independent_sessions(
    running_app: FastAPI,
    committing_sessions: SessionFactory,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    async with _browser(running_app) as laptop, _browser(running_app) as phone:
        await _sign_in(laptop)
        await _sign_in(phone)
        assert len(await all_users(committing_sessions)) == 1
        assert len(await active_sessions(committing_sessions)) == 2
        laptop_me = (await laptop.get(ME)).json()
        phone_me = (await phone.get(ME)).json()
        assert laptop_me["user"] == phone_me["user"]
        assert laptop_me["csrf_token"] != phone_me["csrf_token"]

        # One session's CSRF token does not work for the other session.
        crossed = await phone.post(LOGOUT, headers={CSRF: laptop_me["csrf_token"]})
        assert crossed.status_code == 403

        assert (await _logout(laptop)).status_code == 204
        assert (await laptop.get(ME)).status_code == 401
        assert (await phone.get(ME)).status_code == 200


async def test_another_account_in_the_same_browser_is_another_user(
    browser: httpx.AsyncClient,
    committing_sessions: SessionFactory,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    await _sign_in(browser)
    mock_user(http_mock, user_answer(id=4242, login="second-account"))

    await _sign_in(browser)

    assert (await browser.get(ME)).json()["user"]["login"] == "second-account"
    first, second = await all_users(committing_sessions)
    (active,) = await active_sessions(committing_sessions)
    assert active.user_id == second.id


# --- Sessions end by themselves -------------------------------------------------------


async def _age_session(factory: SessionFactory, **moved: timedelta) -> None:
    """Move the session's times into the past, as if time had gone by."""
    assignments = ", ".join(
        f"{column} = {column} - CAST(:{column} AS interval)" for column in moved
    )
    async with factory() as session, session.begin():
        await session.execute(text(f"UPDATE sessions SET {assignments}"), moved)  # noqa: S608


async def test_session_is_over_after_its_maximum_age(
    browser: httpx.AsyncClient,
    committing_sessions: SessionFactory,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    await _sign_in(browser)
    # Signed in a week and a minute ago, used a moment ago.
    over = timedelta(days=7, minutes=1)
    await _age_session(committing_sessions, created_at=over, expires_at=over)

    assert (await browser.get(ME)).status_code == 401


async def test_session_is_over_after_a_day_without_use(
    browser: httpx.AsyncClient,
    committing_sessions: SessionFactory,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    await _sign_in(browser)
    await _age_session(
        committing_sessions,
        created_at=timedelta(days=2),
        last_seen_at=timedelta(hours=23, minutes=59),
    )
    # Used 23:59 ago: still fine. (That use is recorded.)
    assert (await browser.get(ME)).status_code == 200

    await _age_session(committing_sessions, last_seen_at=timedelta(hours=24, minutes=1))

    assert (await browser.get(ME)).status_code == 401
    # Still within its maximum age, and not revoked: it ended by idling.
    (session,) = await all_sessions(committing_sessions)
    assert session.revoked_at is None


# --- When storing fails ---------------------------------------------------------------


async def test_sign_in_that_cannot_be_stored_leaves_nothing_behind(
    browser: httpx.AsyncClient,
    committing_sessions: SessionFactory,
    http_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    logs: io.StringIO,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)

    async def fail(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError(f"lost the database, token was {DUMMY_ACCESS}")

    monkeypatch.setattr("app.repositories.sessions.create_session", fail)

    callback = await _sign_in(browser)

    # A clean "try again later", no cookie, and no half-created account.
    assert callback.headers["location"] == f"{BASE_URL}/login?error=unavailable"
    assert COOKIE not in browser.cookies
    assert await all_users(committing_sessions) == []
    assert await all_credentials(committing_sessions) == []
    assert await all_sessions(committing_sessions) == []
    assert DUMMY_ACCESS not in logs.getvalue()


# --- The worker's clean-up job --------------------------------------------------------


async def test_worker_job_purges_sessions_that_ended_long_ago(
    browser: httpx.AsyncClient,
    running_app: FastAPI,
    committing_sessions: SessionFactory,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    await _sign_in(browser)
    await _sign_in(browser)  # ends the first session
    ctx = {SESSIONS: running_app.state.session_service}

    # Ended a moment ago: kept for now.
    assert await purge_ended_sessions(ctx) == "deleted=0"
    async with committing_sessions() as session, session.begin():
        await session.execute(
            text(
                "UPDATE sessions SET revoked_at = revoked_at - interval '8 days', "
                "created_at = created_at - interval '9 days', "
                "last_seen_at = last_seen_at - interval '9 days', "
                "expires_at = expires_at - interval '9 days' "
                "WHERE revoked_at IS NOT NULL"
            )
        )

    assert await purge_ended_sessions(ctx) == "deleted=1"

    # The valid session is untouched and still works.
    (left,) = await all_sessions(committing_sessions)
    assert left.revoked_at is None
    assert (await browser.get(ME)).status_code == 200


async def test_worker_job_survives_a_database_outage() -> None:
    class Broken:
        async def purge(self) -> int:
            raise ConnectionError(f"cannot reach the server, {DUMMY_ACCESS}")

    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    # No exception leaves the job: the queue library would log its text.
    assert await purge_ended_sessions({SESSIONS: Broken()}) == "error"

    (event,) = (json.loads(line) for line in buffer.getvalue().splitlines())
    assert event["event"] == "session_purge_error"
    assert event["error_type"] == "ConnectionError"
    assert DUMMY_ACCESS not in buffer.getvalue()
