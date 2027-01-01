"""End to end, without GitHub: signed request -> API -> test PostgreSQL
(the delivery record) and test Redis (the job) -> worker.

Everything here uses the throwaway test database and the throwaway test
Redis. The requests are synthetic and signed with a dummy secret. The API
and the worker commit for real, so the tables are emptied before and after
every test (``committing_sessions``).
"""

import io
import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis

from app.api.rate_limits import KEY_PREFIX
from app.core.config import Settings
from app.core.logging import configure_logging
from app.jobs.queue import create_job_queue, deserialize_job
from app.main import create_app
from app.services.installations import InstallationSyncService
from support.connection_guard import expecting_refusals
from support.database import TEST_DB_SETTINGS
from support.deliveries import (
    SessionFactory,
    all_deliveries,
    change,
    delivery,
    run_worker,
)
from support.installations import (
    INSTALLATION_ID,
    REPO_A,
    at,
    installation_payload,
    installation_row,
)
from support.redis import TEST_REDIS_SETTINGS, assert_safe_test_redis
from support.webhooks import (
    DELIVERY_ID,
    PAYLOAD_MARKER,
    WEBHOOK_SECRET,
    payload_bytes,
    signed_headers,
)

SettingsFactory = Callable[..., Settings]

URL = "/webhooks/github"
ARQ_QUEUE = "arq:queue"
JOB_ID = f"github-delivery:{DELIVERY_ID}"


@pytest.fixture
def settings(make_settings: SettingsFactory) -> Settings:
    return make_settings(
        **TEST_REDIS_SETTINGS, **TEST_DB_SETTINGS, github_webhook_secret=WEBHOOK_SECRET
    )


@pytest.fixture
async def flow_app(
    settings: Settings, redis_client: Redis, committing_sessions: SessionFactory
) -> AsyncIterator[FastAPI]:
    """The real app with its real wiring, pointed at the test services.

    Depends on ``redis_client`` and ``committing_sessions``: both guards
    have run, Redis is empty and so are the tables.
    """
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        # Both Redis clients the app built for itself must pass the guard.
        assert_safe_test_redis(app.state.redis)
        assert_safe_test_redis(app.state.job_queue._redis)
        yield app


@pytest.fixture
async def api(flow_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=flow_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        yield http_client


async def _post(api: httpx.AsyncClient, body: bytes, **kwargs: Any) -> httpx.Response:
    return await api.post(URL, content=body, headers=signed_headers(body, **kwargs))


async def _queued_job_ids(redis_client: Redis) -> list[str]:
    ids: list[str] = await redis_client.zrange(ARQ_QUEUE, 0, -1)
    return [job_id for job_id in ids if job_id.startswith("github-delivery:")]


async def _kept_in_redis(redis_client: Redis) -> list[str]:
    """All keys but the count of the rate limit, which is a number."""
    kept = []
    for key in await redis_client.keys("*"):
        if key.startswith(f"{KEY_PREFIX}:"):
            assert (await redis_client.get(key)).isdecimal()
        else:
            kept.append(key)
    return kept


async def _everything_in_redis(redis_client: Redis) -> str:
    """Every key and every value in the test Redis, as one text."""
    parts: list[str] = []
    for key in await redis_client.keys("*"):
        parts.append(key)
        kind = await redis_client.type(key)
        if kind == "string":
            parts.append(str(await redis_client.get(key)))
        elif kind == "zset":
            parts.extend(await redis_client.zrange(key, 0, -1))
        else:
            pytest.fail(f"unexpected Redis type {kind} for {key}")
    return "\n".join(parts)


# --- API -> PostgreSQL and Redis ---------------------------------------------


async def test_accepted_delivery_is_recorded_in_postgresql_and_queued_in_redis(
    api: httpx.AsyncClient, redis_client: Redis, committing_sessions: SessionFactory
) -> None:
    body = payload_bytes()
    before = datetime.now(UTC)

    response = await _post(api, body)

    assert response.status_code == 202
    assert response.json() == {"status": "accepted", "delivery_id": DELIVERY_ID}
    row = await delivery(committing_sessions, DELIVERY_ID)
    assert (row.status, row.event, row.action) == ("queued", "pull_request", "opened")
    assert (row.github_installation_id, row.github_repository_id) == (4242, 777)
    assert bytes(row.payload) == body
    assert before <= row.received_at <= datetime.now(UTC)
    assert row.expires_at - row.received_at == timedelta(hours=24)
    assert await _queued_job_ids(redis_client) == [JOB_ID]


async def test_redis_holds_a_pointer_to_the_delivery_and_nothing_of_its_content(
    api: httpx.AsyncClient, redis_client: Redis
) -> None:
    await _post(api, payload_bytes())

    raw = await redis_client.get(f"arq:job:{JOB_ID}")

    assert raw is not None
    job = deserialize_job(raw.encode("utf-8"))
    assert job["f"] == "process_github_webhook"
    # arq logs job arguments: the delivery id is all a job carries.
    assert job["a"] == [DELIVERY_ID]
    assert job["k"] == {}
    # Not in the job and not anywhere else in Redis.
    stored = await _everything_in_redis(redis_client)
    assert PAYLOAD_MARKER not in stored
    assert "4242" not in stored
    # Every key has an expiry.
    for key in await redis_client.keys("*"):
        if key != ARQ_QUEUE:
            assert await redis_client.ttl(key) > 0, key


async def test_redelivery_is_a_duplicate_and_queues_nothing(
    api: httpx.AsyncClient, redis_client: Redis, committing_sessions: SessionFactory
) -> None:
    body = payload_bytes()

    first = await _post(api, body)
    second = await _post(api, body)

    assert (first.status_code, second.status_code) == (202, 202)
    assert (first.json()["status"], second.json()["status"]) == (
        "accepted",
        "duplicate",
    )
    assert len(await all_deliveries(committing_sessions)) == 1
    assert await _queued_job_ids(redis_client) == [JOB_ID]


async def test_delivery_id_reused_for_another_body_is_refused_with_409(
    api: httpx.AsyncClient, redis_client: Redis, committing_sessions: SessionFactory
) -> None:
    original = payload_bytes()
    await _post(api, original)

    response = await _post(api, payload_bytes(action="closed"))

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "conflict"
    assert "different payload" in error["message"]
    row = await delivery(committing_sessions, DELIVERY_ID)
    # Counted, and otherwise untouched: the first body is the one processed.
    assert row.conflict_count == 1
    assert bytes(row.payload) == original
    assert await _queued_job_ids(redis_client) == [JOB_ID]


async def test_ping_and_ignored_events_are_stored_nowhere(
    api: httpx.AsyncClient, redis_client: Redis, committing_sessions: SessionFactory
) -> None:
    body = payload_bytes()

    ping = await _post(api, body, event="ping")
    ignored = await _post(api, body, event="star")

    assert (ping.json()["status"], ignored.json()["status"]) == ("pong", "ignored")
    assert await _kept_in_redis(redis_client) == []
    assert await all_deliveries(committing_sessions) == []


async def test_refused_requests_are_stored_nowhere(
    api: httpx.AsyncClient, redis_client: Redis, committing_sessions: SessionFactory
) -> None:
    body = payload_bytes()

    unsigned = await api.post(URL, content=body, headers={"X-GitHub-Event": "ping"})
    tampered = await api.post(URL, content=body + b" ", headers=signed_headers(body))
    not_json = await _post(api, b"not json")

    assert [unsigned.status_code, tampered.status_code, not_json.status_code] == [
        401,
        401,
        400,
    ]
    assert await _kept_in_redis(redis_client) == []
    assert await all_deliveries(committing_sessions) == []


# --- When a store is down --------------------------------------------------------


async def _post_to_app(
    settings: Settings, body: bytes, log_to: io.StringIO | None = None
) -> httpx.Response:
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        if log_to is not None:
            # After the startup, which sets up logging itself.
            configure_logging("INFO", "json", stream=log_to)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http_client:
            return await http_client.post(
                URL, content=body, headers=signed_headers(body)
            )


async def test_database_outage_answers_503_and_queues_nothing(
    make_settings: SettingsFactory, redis_client: Redis
) -> None:
    # Port 1 on this machine: nothing listens there. The connection guard
    # refuses it with the error a dead service causes. Without the record
    # there is no delivery, so there is no 202.
    settings = make_settings(
        **TEST_REDIS_SETTINGS,
        postgres_host="127.0.0.1",
        postgres_port=1,
        github_webhook_secret=WEBHOOK_SECRET,
    )

    with expecting_refusals(as_outage=True) as refusals:
        response = await _post_to_app(settings, payload_bytes())

    # Only the dead service was asked for, and nothing else.
    assert {(r.kind, r.part, r.found) for r in refusals} == {
        ("PostgreSQL", "port", "1")
    }
    assert response.status_code == 503
    assert "Redeliver it later" in response.json()["error"]["message"]
    assert await _kept_in_redis(redis_client) == []


async def test_redis_outage_still_accepts_and_the_worker_finds_the_delivery(
    make_settings: SettingsFactory,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
) -> None:
    # The API cannot reach Redis, so no job is queued ...
    without_redis = make_settings(
        **TEST_DB_SETTINGS,
        redis_host="127.0.0.1",
        redis_port=1,
        github_webhook_secret=WEBHOOK_SECRET,
    )
    buffer = io.StringIO()

    with expecting_refusals(as_outage=True) as refusals:
        response = await _post_to_app(without_redis, payload_bytes(), buffer)

    # Only the dead service was asked for, and nothing else.
    assert {(r.kind, r.part, r.found) for r in refusals} == {("Redis", "port", "1")}
    # ... but the delivery is safe in PostgreSQL, so the answer is 202.
    assert response.json() == {"status": "accepted", "delivery_id": DELIVERY_ID}
    assert "webhook_enqueue_deferred" in buffer.getvalue()
    assert (await delivery(committing_sessions, DELIVERY_ID)).status == "queued"
    assert await _kept_in_redis(redis_client) == []

    # A worker with a working Redis: its sweep queues and processes it.
    await run_worker(settings)

    row = await delivery(committing_sessions, DELIVERY_ID)
    assert (row.status, row.result, row.attempts) == (
        "processed",
        "skipped_no_consent",
        1,
    )


# --- Worker ----------------------------------------------------------------------


async def test_worker_processes_the_delivery_and_removes_the_payload(
    api: httpx.AsyncClient,
    redis_client: Redis,
    settings: Settings,
    committing_sessions: SessionFactory,
) -> None:
    await _post(api, payload_bytes())

    await run_worker(settings)

    row = await delivery(committing_sessions, DELIVERY_ID)
    # A repository CodeSage does not know has no consent.
    assert (row.status, row.result, row.attempts) == (
        "processed",
        "skipped_no_consent",
        1,
    )
    assert row.payload is None
    assert row.finished_at is not None
    # Nothing is left in Redis: no job, no result, no retry counter.
    assert await redis_client.zcard(ARQ_QUEUE) == 0
    assert await redis_client.keys("arq:job:*") == []
    assert await redis_client.keys("arq:result:*") == []


async def test_redis_losing_everything_before_the_job_ran_loses_no_delivery(
    api: httpx.AsyncClient,
    redis_client: Redis,
    settings: Settings,
    committing_sessions: SessionFactory,
) -> None:
    payload = installation_payload("created", at(1), (REPO_A,))
    body = json.dumps(payload).encode()
    await api.post(
        URL, content=body, headers=signed_headers(body, "installation", "lost-0001")
    )
    # Redis restarts without its data: the queued job is gone.
    await redis_client.flushdb()
    assert await redis_client.dbsize() == 0

    await run_worker(settings)

    row = await delivery(committing_sessions, "lost-0001")
    assert (row.status, row.result) == ("processed", "applied")
    assert await installation_row(committing_sessions) is not None


async def test_redis_losing_everything_does_not_make_an_old_delivery_new(
    api: httpx.AsyncClient,
    redis_client: Redis,
    settings: Settings,
    committing_sessions: SessionFactory,
) -> None:
    # Until Phase 1.4 this was the weak spot: Redis remembered the delivery
    # ids, so a Redis without data accepted every old delivery again.
    body = payload_bytes()
    await _post(api, body)
    await run_worker(settings)
    await redis_client.flushdb()

    response = await _post(api, body)
    await run_worker(settings)

    assert response.json()["status"] == "duplicate"
    row = await delivery(committing_sessions, DELIVERY_ID)
    assert (row.status, row.attempts) == ("processed", 1)
    assert await redis_client.keys("arq:job:*") == []


async def test_two_jobs_for_one_delivery_process_it_once(
    api: httpx.AsyncClient,
    redis_client: Redis,
    settings: Settings,
    committing_sessions: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    original = InstallationSyncService.on_installation

    async def counting(self: Any, session: Any, envelope: Any, payload: Any) -> Any:
        calls.append(envelope.delivery_id)
        return await original(self, session, envelope, payload)

    monkeypatch.setattr(InstallationSyncService, "on_installation", counting)
    body = json.dumps(installation_payload("created", at(1), (REPO_A,))).encode()
    await api.post(
        URL, content=body, headers=signed_headers(body, "installation", "twice-0001")
    )
    # A second job for the same delivery under another job id, which the
    # queue's own de-duplication cannot catch.
    queue = create_job_queue(settings)
    try:
        await queue._redis.enqueue_job(
            "process_github_webhook", "twice-0001", _job_id="another-job-id"
        )
    finally:
        await queue.aclose()
    assert await redis_client.zcard(ARQ_QUEUE) == 2

    await run_worker(settings)

    assert calls == ["twice-0001"]
    row = await delivery(committing_sessions, "twice-0001")
    assert (row.status, row.attempts) == ("processed", 1)


async def test_failed_delivery_is_retried_by_a_later_sweep_not_at_once(
    api: httpx.AsyncClient,
    settings: Settings,
    committing_sessions: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = installation_payload("created", at(1), (REPO_A,))
    body = json.dumps(payload).encode()

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"the database went away while handling {PAYLOAD_MARKER}")

    with monkeypatch.context() as patch:
        patch.setattr(InstallationSyncService, "on_installation", broken)
        await api.post(
            URL, content=body, headers=signed_headers(body, "installation", "retry-01")
        )
        await run_worker(settings)

    failed = await delivery(committing_sessions, "retry-01")
    assert (failed.status, failed.attempts) == ("queued", 1)
    assert failed.error_type == "RuntimeError"
    assert failed.payload is not None
    assert await installation_row(committing_sessions) is None

    # The handler works again, but the wait is not over: a worker that
    # starts now (its sweep included) leaves the delivery alone.
    await run_worker(settings)
    assert (await delivery(committing_sessions, "retry-01")).attempts == 1

    # The wait is over.
    await change(
        committing_sessions,
        "retry-01",
        "next_attempt_at = :t",
        t=datetime.now(UTC) - timedelta(seconds=1),
    )
    await run_worker(settings)

    done = await delivery(committing_sessions, "retry-01")
    assert (done.status, done.result, done.attempts) == ("processed", "applied", 2)
    assert done.payload is None
    row = await installation_row(committing_sessions)
    assert row is not None
    assert row.github_installation_id == INSTALLATION_ID


async def test_delivery_left_waiting_for_a_day_is_given_up_when_a_worker_starts(
    api: httpx.AsyncClient,
    redis_client: Redis,
    settings: Settings,
    committing_sessions: SessionFactory,
) -> None:
    # No worker ran for 24 hours.
    await _post(api, payload_bytes())
    await redis_client.flushdb()
    await change(
        committing_sessions,
        DELIVERY_ID,
        "expires_at = :t",
        t=datetime.now(UTC) - timedelta(seconds=1),
    )

    await run_worker(settings)

    row = await delivery(committing_sessions, DELIVERY_ID)
    assert (row.status, row.result, row.attempts) == ("dead", "expired", 0)
    assert row.payload is None


@pytest.mark.parametrize(
    "arguments",
    [
        ({"delivery_id": DELIVERY_ID, "payload": {"a": 1}},),
        (DELIVERY_ID + " OR 1=1",),
        (12345,),
        (),
    ],
)
async def test_job_queued_by_hand_with_other_arguments_is_refused(
    redis_client: Redis,
    settings: Settings,
    committing_sessions: SessionFactory,
    arguments: tuple[Any, ...],
) -> None:
    # Someone with access to Redis queues a job of their own.
    queue = create_job_queue(settings)
    try:
        await queue._redis.enqueue_job("process_github_webhook", *arguments)
    finally:
        await queue.aclose()
    buffer = io.StringIO()
    configure_logging("WARNING", "json", stream=buffer)

    await run_worker(settings)

    # The job ends without doing anything, and its arguments are not in
    # one of our log lines.
    logged = buffer.getvalue()
    assert "webhook_job_arguments_invalid" in logged
    assert "'a': 1" not in logged
    assert "Traceback" not in logged
    assert await redis_client.zcard(ARQ_QUEUE) == 0
    assert await redis_client.keys("arq:result:*") == []


async def test_job_for_a_delivery_that_does_not_exist_ends_quietly(
    redis_client: Redis, settings: Settings, committing_sessions: SessionFactory
) -> None:
    queue = create_job_queue(settings)
    try:
        await queue.enqueue_webhook("never-recorded-0001")
    finally:
        await queue.aclose()
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    await run_worker(settings)

    assert "webhook_job_skipped" in buffer.getvalue()
    assert await all_deliveries(committing_sessions) == []
    assert await redis_client.zcard(ARQ_QUEUE) == 0


async def test_worker_without_a_database_fails_quietly_and_keeps_running(
    make_settings: SettingsFactory, redis_client: Redis
) -> None:
    settings = make_settings(
        **TEST_REDIS_SETTINGS, postgres_host="127.0.0.1", postgres_port=1
    )
    queue = create_job_queue(settings)
    try:
        await queue.enqueue_webhook("some-delivery-0001")
    finally:
        await queue.aclose()
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    with expecting_refusals(as_outage=True) as refusals:
        await run_worker(settings)  # must not raise

    # Only the dead service was asked for, and nothing else.
    assert {(r.kind, r.part, r.found) for r in refusals} == {
        ("PostgreSQL", "port", "1")
    }
    logged = buffer.getvalue()
    lines = [json.loads(line) for line in logged.splitlines() if line.startswith("{")]
    errors = {line["event"]: line for line in lines if line.get("level") == "error"}
    # One line per job, with the class of the error and nothing else.
    assert set(errors) == {
        "webhook_job_error",
        "webhook_recovery_error",
        "budget_clean_up_error",
    }
    assert set(errors["webhook_job_error"]) >= {"delivery_id", "error_type"}
    assert "Traceback" not in logged
    assert TEST_DB_SETTINGS["postgres_password"] not in logged
    assert await redis_client.zcard(ARQ_QUEUE) == 0


# --- Logs of the whole flow ------------------------------------------------------


async def test_no_payload_content_in_any_log_line_of_the_flow(
    api: httpx.AsyncClient, settings: Settings
) -> None:
    buffer = io.StringIO()
    configure_logging("DEBUG", "json", stream=buffer)
    body = payload_bytes()
    headers = signed_headers(body)

    await api.post(URL, content=body, headers=headers)
    await api.post(URL, content=body, headers=headers)
    await api.post(
        URL, content=payload_bytes(action="closed"), headers=signed_headers(body)
    )
    conflict = payload_bytes(action="closed")
    await api.post(URL, content=conflict, headers=signed_headers(conflict))
    await run_worker(settings)

    logged = buffer.getvalue()
    # The API's lines, our job's line and arq's own lines are all there ...
    assert "webhook_accepted" in logged
    assert "webhook_duplicate" in logged
    assert "webhook_delivery_conflict" in logged
    assert "webhook_job_finished" in logged
    assert "skipped_no_consent" in logged
    assert JOB_ID in logged
    # ... and none of them contains payload content or a credential.
    assert PAYLOAD_MARKER not in logged
    assert headers["X-Hub-Signature-256"] not in logged
    assert WEBHOOK_SECRET not in logged
    assert TEST_REDIS_SETTINGS["redis_password"] not in logged
    assert TEST_DB_SETTINGS["postgres_password"] not in logged
