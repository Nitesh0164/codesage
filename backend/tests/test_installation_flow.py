"""End to end, without GitHub: signed request -> API -> test PostgreSQL and
test Redis -> worker -> test PostgreSQL. Also the manual check command,
driven the same way.

Everything here uses the throwaway test Redis and the throwaway test
database. The worker commits for real, so the tables are emptied before and
after every test (``committing_sessions``).
"""

import dataclasses
import io
import json
import tomllib
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.cli import installation_check
from app.cli.installation_check import InstallationCheck, build_steps
from app.core.clock import utc_now
from app.core.config import Settings
from app.core.logging import configure_logging
from app.github.token_cache import KEY_PREFIX
from app.github.webhook_check import Answer
from app.jobs import webhooks as webhook_jobs
from app.jobs import worker as worker_module
from app.jobs.worker import build_worker
from app.main import create_app
from app.repositories.installations import SyntheticCleanupRefusedError
from app.services.installations import InstallationSyncService
from app.services.pull_requests import PullRequestIntake
from app.services.synthetic import (
    SYNTHETIC_ACCOUNT_LOGIN,
    SYNTHETIC_INSTALLATION_ID,
    SYNTHETIC_REPOSITORY_IDS,
    SYNTHETIC_UNKNOWN_REPOSITORY_ID,
    SyntheticDelivery,
    SyntheticRecords,
    SyntheticRepository,
    SyntheticRun,
    SyntheticState,
)
from app.services.webhook_processing import WebhookProcessor
from support.connection_guard import expecting_refusals
from support.database import BACKEND_DIR, TEST_DB_SETTINGS
from support.deliveries import all_deliveries, delivery
from support.installations import (
    INSTALLATION_ID,
    LOGIN_MARKER,
    REPO_A,
    REPO_B,
    REPO_NAME_MARKER,
    SessionFactory,
    at,
    installation_payload,
    installation_row,
    repositories_payload,
    repository_rows,
)
from support.redis import TEST_REDIS_SETTINGS, assert_safe_test_redis
from support.webhooks import WEBHOOK_SECRET, signed_headers

SettingsFactory = Callable[..., Settings]

URL = "/webhooks/github"


@pytest.fixture
def settings(make_settings: SettingsFactory) -> Settings:
    return make_settings(
        **TEST_REDIS_SETTINGS, **TEST_DB_SETTINGS, github_webhook_secret=WEBHOOK_SECRET
    )


@pytest.fixture
async def api(
    settings: Settings, redis_client: Redis, committing_sessions: SessionFactory
) -> AsyncIterator[httpx.AsyncClient]:
    """The real app, pointed at the test Redis and the test database.

    Depends on ``redis_client`` and ``committing_sessions``: both guards
    have run, Redis is empty and so are the tables.
    """
    app: FastAPI = create_app(settings)
    async with app.router.lifespan_context(app):
        assert_safe_test_redis(app.state.redis)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http_client:
            yield http_client


async def _run_worker(settings: Settings) -> None:
    """Run every queued job once, then stop."""
    worker = build_worker(settings, burst=True)
    # A burst worker looks at the queue, waits one poll interval and looks
    # again before it stops. Half a second per run adds up over these tests.
    worker.poll_delay_s = 0.02
    try:
        await worker.async_run()
    finally:
        await worker.close()


async def _deliver(
    api: httpx.AsyncClient,
    settings: Settings,
    event: str,
    payload: dict[str, Any],
    delivery_id: str,
) -> str:
    """Post one signed delivery, run the worker, return the API's status."""
    body = json.dumps(payload).encode("utf-8")
    response = await api.post(
        URL, content=body, headers=signed_headers(body, event, delivery_id)
    )
    assert response.status_code == 202
    await _run_worker(settings)
    status: str = response.json()["status"]
    return status


# --- Request -> worker -> database ---------------------------------------------


async def test_signed_install_event_ends_up_in_the_database(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    payload = installation_payload("created", at(1), (REPO_A, REPO_B))

    status = await _deliver(api, settings, "installation", payload, "install-0001")

    assert status == "accepted"
    row = await installation_row(committing_sessions)
    assert row is not None
    assert row.is_active
    repositories = await repository_rows(committing_sessions)
    assert set(repositories) == {REPO_A, REPO_B}
    assert not any(
        r.reviews_enabled or r.sandbox_approved for r in repositories.values()
    )
    # The delivery is remembered as processed, and its payload is gone.
    record = await delivery(committing_sessions, "install-0001")
    assert (record.status, record.result, record.attempts) == (
        "processed",
        "applied",
        1,
    )
    assert record.payload is None
    assert record.github_installation_id == INSTALLATION_ID
    # The job reports what the handler did, and no name reaches the log.
    logged = buffer.getvalue()
    assert '"outcome": "processed"' in logged
    assert '"result": "applied"' in logged
    assert LOGIN_MARKER not in logged
    assert REPO_NAME_MARKER not in logged


async def test_redelivery_is_a_duplicate_and_runs_no_second_job(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
) -> None:
    payload = installation_payload("created", at(1), (REPO_A,))
    await _deliver(api, settings, "installation", payload, "install-0002")

    status = await _deliver(api, settings, "installation", payload, "install-0002")

    assert status == "duplicate"
    # No job is waiting or was left behind.
    assert await redis_client.zcard("arq:queue") == 0
    assert await redis_client.keys("arq:job:*") == []
    assert (await delivery(committing_sessions, "install-0002")).attempts == 1


async def test_old_events_arriving_again_do_not_change_the_state(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
) -> None:
    created = installation_payload("created", at(1), (REPO_A, REPO_B))
    removed = repositories_payload("removed", at(5), REPO_A)
    suspend = installation_payload("suspend", at(6), suspended_at=at(6))
    await _deliver(api, settings, "installation", created, "life-0001")
    await _deliver(api, settings, "installation_repositories", removed, "life-0002")
    await _deliver(api, settings, "installation", suspend, "life-0003")

    # First line of defence. Redis forgot everything, and the old
    # deliveries are still recognised: PostgreSQL remembers their ids.
    await redis_client.flushdb()
    for event, payload, delivery_id in (
        ("installation", created, "life-0001"),
        ("installation", suspend, "life-0003"),
        ("installation_repositories", removed, "life-0002"),
    ):
        assert await _deliver(api, settings, event, payload, delivery_id) == "duplicate"

    # Second line of defence. The same signed bodies under NEW delivery ids
    # (the id header is not signed) are accepted and processed again, in
    # another order. The event clocks keep the state as it was.
    for event, payload, delivery_id in (
        ("installation", created, "replay-0001"),
        ("installation", suspend, "replay-0003"),
        ("installation_repositories", removed, "replay-0002"),
        ("installation", created, "replay-0004"),
    ):
        assert await _deliver(api, settings, event, payload, delivery_id) == "accepted"
        replayed = await delivery(committing_sessions, delivery_id)
        assert replayed.status == "processed"

    row = await installation_row(committing_sessions)
    assert row is not None
    assert row.suspended_at == at(6)
    repositories = await repository_rows(committing_sessions)
    assert repositories[REPO_A].removed_at is not None
    assert repositories[REPO_B].removed_at is None


async def test_unusable_payload_is_not_a_failed_job(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    payload = installation_payload("created", at(1), (REPO_A,))
    del payload["installation"]["updated_at"]

    await _deliver(api, settings, "installation", payload, "broken-0001")

    # Redelivering the same bytes cannot help, so this is not a failure:
    # the delivery is finished after one attempt and nothing is stored.
    logged = buffer.getvalue()
    assert '"result": "invalid_payload"' in logged
    assert "webhook_job_failed" not in logged
    record = await delivery(committing_sessions, "broken-0001")
    assert (record.status, record.result, record.attempts) == (
        "processed",
        "invalid_payload",
        1,
    )
    assert record.payload is None
    assert await installation_row(committing_sessions) is None


async def test_worker_without_a_database_leaves_the_delivery_for_the_next_one(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
    make_settings: SettingsFactory,
) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    payload = installation_payload("created", at(1), (REPO_A,))
    body = json.dumps(payload).encode("utf-8")
    headers = signed_headers(body, "installation", "retry-0001")
    assert (await api.post(URL, content=body, headers=headers)).status_code == 202

    # A worker whose database does not answer (nothing listens on port 1).
    broken = make_settings(
        **TEST_REDIS_SETTINGS, **(TEST_DB_SETTINGS | {"postgres_port": 1})
    )
    with expecting_refusals(as_outage=True) as refusals:
        await _run_worker(broken)

    # Only the dead service was asked for, and nothing else.
    assert {(r.kind, r.part, r.found) for r in refusals} == {
        ("PostgreSQL", "port", "1")
    }
    logged = buffer.getvalue()
    assert "webhook_job_error" in logged
    assert LOGIN_MARKER not in logged
    # The job is gone from Redis, and the delivery is untouched in
    # PostgreSQL: still waiting, no attempt counted.
    assert await redis_client.keys("arq:job:*") == []
    waiting = await delivery(committing_sessions, "retry-0001")
    assert (waiting.status, waiting.attempts) == ("queued", 0)
    assert await installation_row(committing_sessions) is None

    # No redelivery from GitHub is needed. A worker that can reach the
    # database finds the delivery by itself.
    await _run_worker(settings)
    assert await installation_row(committing_sessions) is not None
    assert (await delivery(committing_sessions, "retry-0001")).status == "processed"


async def test_synthetic_action_of_the_webhook_check_is_ignored(
    api: httpx.AsyncClient, settings: Settings, committing_sessions: SessionFactory
) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    await _deliver(
        api,
        settings,
        "installation",
        {"action": "codesage_synthetic_check", "zen": "synthetic CodeSage check"},
        "synthetic-0001",
    )

    assert '"result": "ignored_action"' in buffer.getvalue()
    assert await installation_row(committing_sessions, INSTALLATION_ID) is None


async def test_revoked_user_authorization_is_noted_by_the_job(
    api: httpx.AsyncClient, settings: Settings, committing_sessions: SessionFactory
) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    payload = {"action": "revoked", "sender": {"id": 31337, "login": LOGIN_MARKER}}

    await _deliver(api, settings, "github_app_authorization", payload, "revoke-0001")

    logged = buffer.getvalue()
    assert '"result": "recorded"' in logged
    assert '"sender_id": 31337' in logged
    assert LOGIN_MARKER not in logged
    record = await delivery(committing_sessions, "revoke-0001")
    assert (record.status, record.result, record.payload) == (
        "processed",
        "recorded",
        None,
    )


# --- The worker's own wiring -------------------------------------------------


async def test_worker_builds_its_services_at_startup_and_closes_the_database(
    settings: Settings, redis_client: Redis
) -> None:
    ctx: dict[str, Any] = {"settings": settings, "redis": redis_client}

    await worker_module.startup(ctx)

    assert isinstance(ctx[webhook_jobs.PROCESSOR], WebhookProcessor)
    engine = ctx["db_engine"]
    assert (engine.url.host, engine.url.port) == ("127.0.0.1", 55433)

    await worker_module.shutdown(ctx)
    # Disposed: the pool holds no open connection.
    assert engine.pool.checkedout() == 0
    # A worker that never started has nothing to close.
    await worker_module.shutdown({})


def test_worker_is_given_the_settings_and_both_hooks(settings: Settings) -> None:
    worker = build_worker(settings, burst=True)

    assert worker.ctx["settings"] is settings
    assert worker.on_startup is worker_module.startup
    # Without the shutdown hook the database connections would stay open.
    assert worker.on_shutdown is worker_module.shutdown


# --- The manual check command ------------------------------------------------


class _Check:
    """The check command wired to the in-process app and a burst worker."""

    def __init__(
        self,
        api: httpx.AsyncClient,
        settings: Settings,
        redis: Redis,
        sessions: SessionFactory,
        *,
        run_worker: bool = True,
    ) -> None:
        self.lines: list[str] = []
        self.sent: list[tuple[bytes, dict[str, str]]] = []
        self._api = api
        self._settings = settings
        self._run_worker = run_worker
        self.check = InstallationCheck(
            secret=WEBHOOK_SECRET.encode("utf-8"),
            send=self._send,
            records=SyntheticRecords(sessions),
            redis=redis,
            out=self.lines.append,
            worker_wait_seconds=0.3,
        )

    async def _send(self, body: bytes, headers: dict[str, str]) -> Answer:
        self.sent.append((body, headers))
        response = await self._api.post(URL, content=body, headers=headers)
        if self._run_worker:
            await _run_worker(self._settings)
        return Answer(response.status_code, response.json().get("status"))

    @property
    def output(self) -> str:
        return "\n".join(self.lines)


async def test_check_passes_every_step_and_cleans_up_after_itself(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
) -> None:
    run = _Check(api, settings, redis_client, committing_sessions)

    code = await run.check.run()

    assert code == 0, run.output
    assert run.output.count("PASS") == 12
    assert "FAIL" not in run.output
    assert "All 12 checks passed." in run.lines
    # Twelve steps, two of them sent twice under one id: twelve records.
    assert (
        "Cleanup: removed 1 installation, 3 repositories and 12 delivery "
        "records (the synthetic ones only)." in run.lines
    )
    # Nothing of the check is left: no rows, no cached token entry.
    assert await SyntheticRecords(committing_sessions).state() is None
    assert await repository_rows(committing_sessions) == {}
    assert await all_deliveries(committing_sessions) == []
    async with committing_sessions() as session:
        runs = await session.execute(text("SELECT count(*) FROM review_runs"))
        assert runs.scalar_one() == 0
    assert await redis_client.keys(f"{KEY_PREFIX}:*") == []
    # The secret was used to sign and appears nowhere.
    assert WEBHOOK_SECRET not in run.output
    assert "sha256=" not in run.output


async def test_check_leaves_other_installations_alone(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
) -> None:
    # A real-looking installation exists before the check runs.
    payload = installation_payload("created", at(1), (REPO_A, REPO_B))
    await _deliver(api, settings, "installation", payload, "existing-0001")
    before = (
        await installation_row(committing_sessions),
        await repository_rows(committing_sessions),
    )
    assert before[0] is not None

    code = await _Check(api, settings, redis_client, committing_sessions).check.run()

    assert code == 0
    row = await installation_row(committing_sessions)
    assert row is not None
    assert row.updated_at == before[0].updated_at
    # The delivery record of the other installation is still there.
    assert [r.delivery_id for r in await all_deliveries(committing_sessions)] == [
        "existing-0001"
    ]
    repositories = await repository_rows(committing_sessions)
    assert set(repositories) == {REPO_A, REPO_B}
    assert all(
        repositories[key].updated_at == before[1][key].updated_at
        for key in repositories
    )


async def test_check_removes_what_an_interrupted_run_left_behind(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
) -> None:
    # An earlier run got as far as the uninstall and was then stopped.
    for step in build_steps(utc_now())[:11]:
        await _deliver(api, settings, step.event, step.payload, step.delivery_id)
    left = await SyntheticRecords(committing_sessions).state()
    assert left is not None
    assert left.uninstalled

    run = _Check(api, settings, redis_client, committing_sessions)
    code = await run.check.run()

    # Without the cleanup at the start every step would hit "uninstalled".
    assert code == 0, run.output
    assert run.lines[0] == "Removed the records of an earlier, interrupted run."


async def test_check_stops_and_cleans_up_when_no_worker_runs(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
) -> None:
    run = _Check(api, settings, redis_client, committing_sessions, run_worker=False)

    code = await run.check.run()

    assert code == 6
    assert " 1. FAIL (the job did not finish)" in run.lines[0]
    assert "Is the worker running? Start it: uv run poe worker" in run.lines
    assert len(run.sent) == 1
    # The delivery that still waited is deleted with the rest. A worker
    # that starts later finds nothing to process, so the synthetic
    # installation is not created after the check has ended.
    assert run.lines[-1] == (
        "Cleanup: removed 0 installation, 0 repositories and 1 delivery "
        "records (the synthetic ones only)."
    )
    await _run_worker(settings)
    assert await SyntheticRecords(committing_sessions).state() is None
    assert await all_deliveries(committing_sessions) == []


async def test_check_reports_a_broken_rule_as_a_failure(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A handler that ignores repository events: later steps must notice.
    async def does_nothing(
        self: Any, session: Any, envelope: Any, payload: dict[str, Any]
    ) -> str:
        return "applied"

    monkeypatch.setattr(
        InstallationSyncService, "on_installation_repositories", does_nothing
    )
    run = _Check(api, settings, redis_client, committing_sessions)

    code = await run.check.run()

    assert code == 4
    assert " 2. FAIL (2 active repositories)  repository added" in run.lines
    assert any(line.endswith("of 12 checks failed.") for line in run.lines)
    # Cleaned up all the same.
    assert await SyntheticRecords(committing_sessions).state() is None


async def test_check_reports_an_unexpected_answer_from_the_api(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
) -> None:
    run = _Check(api, settings, redis_client, committing_sessions)

    async def refuses(body: bytes, headers: dict[str, str]) -> Answer:
        return Answer(401, None)

    run.check._send = refuses

    assert await run.check.run() == 4
    assert " 1. FAIL (answer 401 None)" in run.lines[0]


async def test_check_fails_if_a_redelivery_is_not_answered_as_a_duplicate(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
) -> None:
    run = _Check(api, settings, redis_client, committing_sessions)
    real = run.check._send
    seen: set[str] = set()

    async def forgets_duplicates(body: bytes, headers: dict[str, str]) -> Answer:
        # An API without dedupe would say "accepted" to the second send.
        delivery = headers["X-GitHub-Delivery"]
        if delivery in seen:
            return Answer(202, "accepted")
        seen.add(delivery)
        return await real(body, headers)

    run.check._send = forgets_duplicates

    assert await run.check.run() == 4
    assert " 1. FAIL (second answer 202 accepted)" in run.lines[0]


async def test_check_reports_a_delivery_the_api_accepted_but_did_not_record(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
) -> None:
    run = _Check(api, settings, redis_client, committing_sessions)

    async def answers_without_recording(body: bytes, headers: dict[str, str]) -> Answer:
        return Answer(202, "accepted")

    run.check._send = answers_without_recording

    assert await run.check.run() == 4
    assert " 1. FAIL (the delivery was not recorded)" in run.lines[0]


async def test_check_reports_a_delivery_that_was_given_up(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def given_up(self: SyntheticRecords, delivery_id: str) -> SyntheticDelivery:
        return SyntheticDelivery(status="dead", result="attempts_exhausted", attempts=5)

    monkeypatch.setattr(SyntheticRecords, "delivery", given_up)
    run = _Check(api, settings, redis_client, committing_sessions)

    assert await run.check.run() == 4
    assert " 1. FAIL (the delivery was given up (attempts_exhausted))" in run.lines[0]
    # Cleaned up all the same.
    assert await all_deliveries(committing_sessions) == []


def _state(
    *,
    suspended: bool = False,
    uninstalled: bool = False,
    active: tuple[int, ...] = (),
    removed: tuple[int, ...] = (),
    switched_on: bool = False,
) -> SyntheticState:
    return SyntheticState(
        suspended=suspended,
        uninstalled=uninstalled,
        repositories=tuple(
            SyntheticRepository(repository_id, False, switched_on, False)
            for repository_id in active
        )
        + tuple(
            SyntheticRepository(repository_id, True, False, False)
            for repository_id in removed
        ),
    )


@pytest.mark.parametrize(
    ("state", "cache_entry_gone", "problem"),
    [
        (_state(active=(1,), removed=(2,)), True, None),
        (None, True, "no installation row"),
        (
            _state(uninstalled=True, active=(1,), removed=(2,)),
            True,
            "uninstalled is True",
        ),
        (_state(suspended=True, active=(1,), removed=(2,)), True, "suspended is True"),
        (_state(active=(1, 3), removed=(2,)), True, "2 active repositories"),
        (_state(active=(1,)), True, "0 removed repositories"),
        (
            _state(active=(1,), removed=(2,), switched_on=True),
            True,
            "a repository has reviews or the sandbox switched on",
        ),
        (
            _state(active=(1,), removed=(2,)),
            False,
            "the cached token entry was not dropped",
        ),
    ],
)
def test_check_expectation_names_what_is_wrong(
    state: SyntheticState | None, cache_entry_gone: bool, problem: str | None
) -> None:
    expectation = installation_check._expect(
        active={1}, removed={2}, cache_entry_gone=True
    )

    assert expectation(state, cache_entry_gone) == problem


_RUN = SyntheticRun(1, 1, "skipped_no_consent")


@pytest.mark.parametrize(
    "runs",
    [
        (),
        (_RUN, _RUN),
        (SyntheticRun(2, 1, "skipped_no_consent"),),
        (SyntheticRun(1, 2, "skipped_no_consent"),),
        (SyntheticRun(1, 1, "skipped_reviews_off"),),
    ],
)
def test_check_notices_a_missing_a_second_and_a_wrong_run(
    runs: tuple[SyntheticRun, ...],
) -> None:
    expectation = installation_check._expect(active={1}, runs=(_RUN,))
    state = _state(active=(1,))

    assert expectation(dataclasses.replace(state, runs=(_RUN,)), True) is None
    problem = expectation(dataclasses.replace(state, runs=runs), True)
    assert problem == f"{len(runs)} runs, or not the expected ones"


async def test_check_reports_a_pull_request_that_ended_with_another_result(
    api: httpx.AsyncClient,
    settings: Settings,
    redis_client: Redis,
    committing_sessions: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def lets_everything_through(*args: Any) -> str:
        return "not_implemented"

    monkeypatch.setattr(PullRequestIntake, "on_pull_request", lets_everything_through)
    run = _Check(api, settings, redis_client, committing_sessions)

    assert await run.check.run() == 4
    failed = [line for line in run.lines if "FAIL" in line]
    assert [line[:3] for line in failed] == [" 5.", " 6."]
    assert all("(result not_implemented)" in line for line in failed)


def test_check_events_are_synthetic_and_carry_no_real_names() -> None:
    steps = build_steps(utc_now())

    assert len(steps) == 12
    pull_requests = [step for step in steps if step.event == "pull_request"]
    # Ids and numbers only: no name, no title, no author.
    assert [step.payload for step in pull_requests] == [
        {
            "action": "opened",
            "number": 1,
            "installation": {"id": SYNTHETIC_INSTALLATION_ID},
            "repository": {"id": repository_id},
        }
        for repository_id in (
            SYNTHETIC_REPOSITORY_IDS[1],
            SYNTHETIC_UNKNOWN_REPOSITORY_ID,
        )
    ]
    assert SYNTHETIC_UNKNOWN_REPOSITORY_ID not in SYNTHETIC_REPOSITORY_IDS
    for step in steps:
        if step in pull_requests:
            continue
        installation = step.payload["installation"]
        assert installation["id"] == SYNTHETIC_INSTALLATION_ID
        assert installation["account"]["login"] == SYNTHETIC_ACCOUNT_LOGIN
        listed = [
            repository["id"]
            for key in ("repositories", "repositories_added", "repositories_removed")
            for repository in step.payload.get(key, [])
        ]
        assert set(listed) <= set(SYNTHETIC_REPOSITORY_IDS)
    # Every step is its own delivery.
    assert len({step.delivery_id for step in steps}) == len(steps)


# --- The command line around the check ----------------------------------------


async def test_run_needs_the_webhook_secret(make_settings: SettingsFactory) -> None:
    lines: list[str] = []

    code = await installation_check.run(make_settings(), out=lines.append)

    assert code == 2
    assert "GITHUB_WEBHOOK_SECRET is not set" in lines[0]


@pytest.mark.parametrize(
    "error",
    [
        ProgrammingError("SELECT secret_statement", {}, Exception("no such table")),
        ConnectionRefusedError("connection refused by 127.0.0.1"),
    ],
)
async def test_run_explains_what_the_check_needs_without_driver_details(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    async def fails(self: InstallationCheck) -> int:
        raise error

    monkeypatch.setattr(InstallationCheck, "run", fails)
    lines: list[str] = []

    code = await installation_check.run(settings, out=lines.append)

    printed = "\n".join(lines)
    assert code == 3
    assert "uv run poe db-upgrade" in printed
    assert "uv run poe worker" in printed
    # The type of the error, not its text.
    assert "secret_statement" not in printed
    assert "connection refused" not in printed


async def test_run_reports_a_refused_cleanup(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(self: InstallationCheck) -> int:
        raise SyntheticCleanupRefusedError("not ours")

    monkeypatch.setattr(InstallationCheck, "run", refused)
    lines: list[str] = []

    assert await installation_check.run(settings, out=lines.append) == 7
    assert "Nothing was deleted." in "\n".join(lines)


def test_main_reports_invalid_settings_without_values(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("POSTGRES_PASSWORD", "p" * 32)
    monkeypatch.setenv("REDIS_PASSWORD", "r" * 32)
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "short-recognisable-value")

    with pytest.raises(SystemExit) as caught:
        installation_check.main()

    printed = capsys.readouterr().out
    assert caught.value.code == 1
    assert "github_webhook_secret" in printed
    assert "short-recognisable-value" not in printed


def test_main_exits_with_the_result_of_the_check(
    monkeypatch: pytest.MonkeyPatch, make_settings: SettingsFactory
) -> None:
    async def passed(settings: Settings) -> int:
        return 0

    monkeypatch.setattr(installation_check, "get_settings", lambda: make_settings())
    monkeypatch.setattr(installation_check, "run", passed)

    with pytest.raises(SystemExit) as caught:
        installation_check.main()

    assert caught.value.code == 0


def test_poe_task_for_the_installation_check_exists() -> None:
    text = (BACKEND_DIR / "pyproject.toml").read_text(encoding="utf-8")
    tasks = tomllib.loads(text)["tool"]["poe"]["tasks"]

    assert tasks["installation-check"] == {
        "help": tasks["installation-check"]["help"],
        "cmd": "python -m app.cli.installation_check",
        "cwd": "..",
    }
