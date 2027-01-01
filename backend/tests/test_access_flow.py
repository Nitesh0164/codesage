"""The access sync end to end, without GitHub.

browser -> API -> test PostgreSQL and test Redis -> worker -> (mocked)
GitHub -> test PostgreSQL -> API.

The worker commits for real, so the tables are emptied before and after
every test (``committing_sessions``). Every request to GitHub is answered
by the mock router; an unexpected one fails the test.
"""

import io
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from redis.asyncio import Redis

from app.core.config import Settings
from app.core.logging import configure_logging
from app.jobs import access as access_jobs
from app.jobs import worker as worker_module
from app.jobs.access import ACCESS_SYNC, dispatch_access_syncs, sync_user_access
from app.jobs.queue import JobQueue, create_job_queue
from app.jobs.worker import build_worker
from app.main import create_app
from app.services.access_sync import AccessSyncOutcome, AccessSyncService
from app.services.accounts import LoginRecorder
from support.access import access_rows, flags_for
from support.accounts import (
    MovingClock,
    SessionFactory,
    active_sessions,
    all_credentials,
    all_users,
    github_user,
    recorder,
    user_tokens,
)
from support.database import TEST_DB_SETTINGS
from support.installations import (
    INSTALLATION_ID,
    LOGIN_MARKER,
    REPO_A,
    REPO_B,
    REPO_NAME_MARKER,
    at,
    installation_payload,
)
from support.keys import DUMMY_KEY
from support.oauth import (
    BASE_URL,
    CLIENT_ID,
    DUMMY_ACCESS,
    DUMMY_CLIENT_SECRET,
    DUMMY_CODE,
    DUMMY_REFRESH,
    GITHUB_USER_ID,
    LOGIN_NAME,
    mock_exchange,
    mock_user,
    query_of,
)
from support.redis import TEST_REDIS_SETTINGS
from support.webhooks import WEBHOOK_SECRET, signed_headers

SettingsFactory = Callable[..., Settings]

API = "https://api.github.com"
ME = "/api/v1/me"
WEBHOOK = "/webhooks/github"


@pytest.fixture
def settings(make_settings: SettingsFactory, app_key_file: Path) -> Settings:
    return make_settings(
        **TEST_DB_SETTINGS,
        **TEST_REDIS_SETTINGS,
        github_app_client_id=CLIENT_ID,
        github_app_private_key_path=app_key_file,
        github_app_client_secret=DUMMY_CLIENT_SECRET,
        token_encryption_keys=DUMMY_KEY,
        github_webhook_secret=WEBHOOK_SECRET,
    )


@pytest.fixture
async def running_app(
    settings: Settings, committing_sessions: SessionFactory, redis_client: Redis
) -> AsyncIterator[FastAPI]:
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        yield app


@pytest.fixture
async def browser(running_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=running_app), base_url=BASE_URL
    ) as client:
        yield client


@pytest.fixture
def logs(running_app: FastAPI) -> io.StringIO:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    return buffer


async def _run_worker(settings: Settings) -> None:
    """Run every queued job (and the start-up jobs) once, then stop."""
    worker = build_worker(settings, burst=True)
    worker.poll_delay_s = 0.02
    try:
        await worker.async_run()
    finally:
        await worker.close()


async def _deliver(
    browser: httpx.AsyncClient, event: str, payload: dict[str, Any], delivery_id: str
) -> None:
    body = json.dumps(payload).encode("utf-8")
    response = await browser.post(
        WEBHOOK, content=body, headers=signed_headers(body, event, delivery_id)
    )
    assert response.status_code == 202


async def _sign_in(browser: httpx.AsyncClient, router: respx.MockRouter) -> None:
    mock_exchange(router)
    mock_user(router)
    start = await browser.get("/auth/github/login", params={"next": "/"})
    state = query_of(start.headers["location"])["state"]
    done = await browser.get(
        "/auth/github/callback", params={"code": DUMMY_CODE, "state": state}
    )
    assert done.status_code == 302


def _mock_github_listings(
    router: respx.MockRouter, **repositories: str
) -> tuple[respx.Route, respx.Route]:
    """GitHub's two listings for the signed-in user. ``r701="admin"``."""
    installations = router.get(f"{API}/user/installations").mock(
        return_value=httpx.Response(
            200,
            json={
                "total_count": 1,
                "installations": [
                    {
                        "id": INSTALLATION_ID,
                        "account": {"login": LOGIN_MARKER, "id": 9001},
                        "suspended_at": None,
                    }
                ],
            },
        )
    )
    listed = router.get(
        f"{API}/user/installations/{INSTALLATION_ID}/repositories"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "total_count": len(repositories),
                "repositories": [
                    {
                        "id": int(name[1:]),
                        "full_name": f"{REPO_NAME_MARKER}/{name}",
                        "private": True,
                        "permissions": flags_for(permission),
                    }
                    for name, permission in repositories.items()
                ],
            },
        )
    )
    return installations, listed


async def _install(browser: httpx.AsyncClient, settings: Settings) -> None:
    await _deliver(
        browser,
        "installation",
        installation_payload("created", at(0), (REPO_A, REPO_B)),
        "install-0001",
    )
    await _run_worker(settings)


# --- The whole way --------------------------------------------------------------------


async def test_sign_in_then_the_worker_syncs_and_me_shows_when(
    browser: httpx.AsyncClient,
    settings: Settings,
    committing_sessions: SessionFactory,
    http_mock: respx.MockRouter,
    logs: io.StringIO,
) -> None:
    await _install(browser, settings)
    installations, listed = _mock_github_listings(http_mock, r701="admin", r702="read")

    await _sign_in(browser, http_mock)
    # Signed in, not synced yet: no access, and /me says so.
    assert (await browser.get(ME)).json()["access_synced_at"] is None
    assert await access_rows(committing_sessions) == {}

    await _run_worker(settings)

    (user,) = await all_users(committing_sessions)
    assert await access_rows(committing_sessions) == {
        (user.id, REPO_A): "admin",
        (user.id, REPO_B): "read",
    }
    me = (await browser.get(ME)).json()
    assert me["access_synced_at"] is not None
    # /me still tells who, when and the CSRF token. No repository list.
    assert set(me) == {
        "user",
        "session",
        "csrf_token",
        "access_synced_at",
        "is_admin",
        "github_app_slug",
    }
    # GitHub was asked with the user's own token, once per listing.
    assert installations.call_count == 1
    assert listed.call_count == 1
    for route in (installations, listed):
        request = route.calls.last.request
        assert request.headers["authorization"] == f"Bearer {DUMMY_ACCESS}"
        assert dict(request.url.params) == {"per_page": "100", "page": "1"}
    # Nothing secret and no name in the log.
    logged = logs.getvalue()
    assert '"event": "access_synced"' in logged
    for secret in (
        DUMMY_ACCESS,
        DUMMY_REFRESH,
        DUMMY_CLIENT_SECRET,
        DUMMY_KEY,
        LOGIN_NAME,
        LOGIN_MARKER,
        REPO_NAME_MARKER,
    ):
        assert secret not in logged


async def test_lost_queue_loses_no_sync(
    browser: httpx.AsyncClient,
    settings: Settings,
    committing_sessions: SessionFactory,
    redis_client: Redis,
    http_mock: respx.MockRouter,
) -> None:
    await _install(browser, settings)
    _mock_github_listings(http_mock, r701="write")
    await _sign_in(browser, http_mock)
    # Redis loses everything: the queued sync job is gone.
    await redis_client.flushdb()

    await _run_worker(settings)

    # The request for a sync is in PostgreSQL. The worker's dispatcher,
    # which runs when the worker starts, found it and queued the job again.
    (user,) = await all_users(committing_sessions)
    assert await access_rows(committing_sessions) == {(user.id, REPO_A): "write"}


async def test_signed_revocation_event_signs_the_user_out_everywhere(
    browser: httpx.AsyncClient,
    settings: Settings,
    committing_sessions: SessionFactory,
    http_mock: respx.MockRouter,
) -> None:
    await _install(browser, settings)
    _mock_github_listings(http_mock, r701="admin")
    await _sign_in(browser, http_mock)
    await _run_worker(settings)
    assert len(await access_rows(committing_sessions)) == 1
    assert (await browser.get(ME)).status_code == 200

    await _deliver(
        browser,
        "github_app_authorization",
        {"action": "revoked", "sender": {"id": GITHUB_USER_ID, "login": LOGIN_NAME}},
        "revoke-0001",
    )
    # Accepted, not yet processed: nothing changed.
    assert (await browser.get(ME)).status_code == 200
    await _run_worker(settings)

    # The very next request with the old cookie is refused.
    assert (await browser.get(ME)).status_code == 401
    assert await access_rows(committing_sessions) == {}
    assert await all_credentials(committing_sessions) == []
    assert await active_sessions(committing_sessions) == []


async def test_token_rejected_by_github_signs_the_user_out(
    browser: httpx.AsyncClient,
    settings: Settings,
    committing_sessions: SessionFactory,
    http_mock: respx.MockRouter,
) -> None:
    await _install(browser, settings)
    http_mock.get(f"{API}/user/installations").mock(
        return_value=httpx.Response(401, json={"message": "Bad credentials"})
    )
    await _sign_in(browser, http_mock)

    await _run_worker(settings)

    assert (await browser.get(ME)).status_code == 401
    assert await all_credentials(committing_sessions) == []


async def test_github_outage_keeps_the_login_and_grants_nothing(
    browser: httpx.AsyncClient,
    settings: Settings,
    committing_sessions: SessionFactory,
    http_mock: respx.MockRouter,
) -> None:
    await _install(browser, settings)
    route = http_mock.get(f"{API}/user/installations").mock(
        return_value=httpx.Response(503)
    )
    await _sign_in(browser, http_mock)

    await _run_worker(settings)
    await _run_worker(settings)

    me = await browser.get(ME)
    assert me.status_code == 200
    assert me.json()["access_synced_at"] is None
    assert await access_rows(committing_sessions) == {}
    assert len(await all_credentials(committing_sessions)) == 1
    # Asked once. The dispatcher may queue a second job while the first
    # is still running, and the second worker run starts a third look:
    # each finds the waiting time and leaves GitHub alone.
    assert route.call_count == 1
    (user,) = await all_users(committing_sessions)
    assert user.access_sync_retry_at is not None


# --- The queue ------------------------------------------------------------------------


async def test_there_is_never_more_than_one_queued_sync_per_user(
    settings: Settings, redis_client: Redis
) -> None:
    queue = create_job_queue(settings)
    try:
        results = [
            await queue.enqueue_access_sync(7),
            await queue.enqueue_access_sync(7),
            await queue.enqueue_access_sync(8),
            await queue.enqueue_access_sync(7),
        ]
    finally:
        await queue.aclose()

    assert results == [True, False, True, False]
    keys = sorted(await redis_client.keys("arq:job:*"))
    assert keys == ["arq:job:access-sync:7", "arq:job:access-sync:8"]
    # The job is a pointer: our numeric id and nothing else.
    job = json.loads(await redis_client.get("arq:job:access-sync:7"))
    assert (job["f"], job["a"], job["k"]) == ("sync_user_access", [7], {})


async def test_sign_in_succeeds_when_the_sync_cannot_be_queued(
    session_factory: SessionFactory,
) -> None:
    asked: list[int] = []

    async def broken_queue(user_id: int) -> bool:
        asked.append(user_id)
        raise ConnectionError("redis is down: dummy-detail-must-not-be-logged")

    clock = MovingClock()
    sign_in = LoginRecorder(
        session_factory,
        recorder(session_factory)._cipher,
        max_age=recorder(session_factory)._max_age,
        request_access_sync=broken_queue,
        clock=clock,
    )
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    session = await sign_in(github_user(), user_tokens(), None)

    assert session.token
    (user,) = await all_users(session_factory)
    assert asked == [user.id]
    # The request itself is in the database, where the dispatcher finds it.
    assert user.access_sync_requested_at == clock.now
    logged = buffer.getvalue()
    assert '"event": "access_sync_not_queued"' in logged
    assert '"error_type": "ConnectionError"' in logged
    assert "dummy-detail-must-not-be-logged" not in logged


# --- The jobs -------------------------------------------------------------------------


class _Service:
    def __init__(self) -> None:
        self.synced: list[int] = []
        self.fail: Exception | None = None

    async def sync_if_due(self, user_id: int) -> AccessSyncOutcome:
        if self.fail is not None:
            raise self.fail
        self.synced.append(user_id)
        return AccessSyncOutcome.SYNCED

    async def dispatch(self, enqueue: Any) -> Any:
        if self.fail is not None:
            raise self.fail
        from app.services.access_sync import DispatchReport

        return DispatchReport(due=3, queued=2, expired_rows=5)


@pytest.mark.parametrize(
    "argument", [None, "7", 7.0, True, 0, -1, 2**63, [7], {"id": 7}]
)
async def test_sync_job_refuses_anything_but_a_positive_user_id(argument: Any) -> None:
    service = _Service()

    result = await sync_user_access({ACCESS_SYNC: service}, argument)

    assert result == "invalid"
    assert service.synced == []


async def test_jobs_report_outcomes_and_let_no_exception_out() -> None:
    service = _Service()
    ctx: dict[str, Any] = {ACCESS_SYNC: service, "redis": None}
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    assert await sync_user_access(ctx, 7) == "synced"
    assert await dispatch_access_syncs(ctx) == "due=3 queued=2 expired_rows=5"
    service.fail = RuntimeError("dummy-detail-must-not-be-logged")
    assert await sync_user_access(ctx, 7) == "error"
    assert await dispatch_access_syncs(ctx) == "error"

    logged = buffer.getvalue()
    assert '"event": "access_sync_job_error"' in logged
    assert '"event": "access_dispatch_error"' in logged
    assert logged.count('"error_type": "RuntimeError"') == 2
    assert "dummy-detail-must-not-be-logged" not in logged


async def test_jobs_do_nothing_when_sign_in_is_not_configured() -> None:
    ctx: dict[str, Any] = {ACCESS_SYNC: None, "redis": None}

    assert await sync_user_access(ctx, 7) == "not_configured"
    assert await dispatch_access_syncs(ctx) == "not_configured"


async def test_worker_builds_the_sync_only_when_sign_in_is_configured(
    settings: Settings, make_settings: SettingsFactory, redis_client: Redis
) -> None:
    configured: dict[str, Any] = {"settings": settings, "redis": redis_client}
    bare: dict[str, Any] = {
        "settings": make_settings(**TEST_DB_SETTINGS, **TEST_REDIS_SETTINGS),
        "redis": redis_client,
    }

    await worker_module.startup(configured)
    await worker_module.startup(bare)

    assert isinstance(configured[access_jobs.ACCESS_SYNC], AccessSyncService)
    assert bare[access_jobs.ACCESS_SYNC] is None
    await worker_module.shutdown(configured)
    await worker_module.shutdown(bare)


async def test_dispatch_job_queues_through_the_workers_own_redis(
    settings: Settings, redis_client: Redis
) -> None:
    queue = create_job_queue(settings)

    class Due(_Service):
        async def dispatch(self, enqueue: Any) -> Any:
            from app.services.access_sync import DispatchReport

            queued = [await enqueue(11), await enqueue(12), await enqueue(11)]
            return DispatchReport(due=3, queued=sum(queued), expired_rows=0)

    try:
        result = await dispatch_access_syncs(
            {ACCESS_SYNC: Due(), "redis": queue._redis}
        )
    finally:
        await queue.aclose()

    assert result == "due=3 queued=2 expired_rows=0"
    assert sorted(await redis_client.keys("arq:job:*")) == [
        "arq:job:access-sync:11",
        "arq:job:access-sync:12",
    ]
    assert isinstance(queue, JobQueue)
