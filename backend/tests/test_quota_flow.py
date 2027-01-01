"""The review quota end to end: signed request -> API -> PostgreSQL and Redis
-> worker -> one comment at a mocked GitHub.

What each part decides is tested next to it (``test_review_quota``,
``test_quota_notice``). Here it is about the wiring of ``worker.py`` and
``jobs/webhooks.py``: the job for the comment exists only once the blocked run
is committed, and whatever goes wrong with it, the delivery stays done.

Everything really commits, in the throwaway test database.
"""

import json
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from redis.asyncio import Redis
from sqlalchemy import text
from structlog.testing import capture_logs

from app.core.clock import utc_now
from app.core.config import Settings
from app.jobs import worker as worker_module
from app.jobs.queue import REVIEW_QUEUE, JobQueue
from app.jobs.quota_notice import QUOTA_NOTICE, post_quota_notice
from app.jobs.review_worker import build_review_worker
from app.jobs.webhooks import RUN_FOLLOW_UP
from app.jobs.worker import build_worker
from app.main import create_app
from app.services.quota_notice import QuotaNotice
from app.services.review_quota import QuotaDefaults
from app.services.run_follow_up import RunFollowUp
from support.accounts import SessionFactory
from support.authz import TwoTenants, two_tenants
from support.database import TEST_DB_SETTINGS
from support.deliveries import LEAK_MARKER, delivery
from support.github import API, CLIENT_ID, NOW, mock_token
from support.installations import INSTALLATION_ID, REPO_A
from support.redis import TEST_REDIS_SETTINGS, assert_safe_test_redis
from support.webhooks import WEBHOOK_SECRET, signed_headers

SettingsFactory = Callable[..., Settings]

NUMBER = 17
COMMENTS = f"{API}/repositories/{REPO_A}/issues/{NUMBER}/comments"


class Flow:
    def __init__(
        self, t: TwoTenants, settings: Settings, api: httpx.AsyncClient, redis: Redis
    ) -> None:
        self.t, self.settings, self.api, self.redis = t, settings, api, redis

    async def send(self, delivery_id: str, action: str = "opened") -> str:
        """GitHub's request. Returns what the API says about it."""
        payload = {
            "action": action,
            "number": NUMBER,
            "installation": {"id": INSTALLATION_ID},
            "repository": {"id": REPO_A, "full_name": LEAK_MARKER},
            "pull_request": {"title": LEAK_MARKER},
        }
        body = json.dumps(payload).encode()
        answer = await self.api.post(
            "/webhooks/github",
            content=body,
            headers=signed_headers(body, "pull_request", delivery_id),
        )
        assert answer.status_code == 202
        return str(answer.json()["status"])

    async def work(self) -> None:
        """A worker runs until nothing is queued any more. A burst worker may
        stop before it has seen a job that one of its own jobs has queued."""
        for _ in range(5):
            worker = build_worker(self.settings, burst=True)
            worker.poll_delay_s = 0.02
            try:
                await worker.async_run()
            finally:
                await worker.close()
            if await self.redis.zcard("arq:queue") == 0:
                return
        raise AssertionError("the queue never got empty")

    async def runs(self) -> list[tuple[str, str, bool]]:
        """(delivery, status, whether its comment was claimed)."""
        async with self.t.world.factory() as session:
            found = await session.execute(
                text(
                    "SELECT delivery_id, status, notice_claimed_at IS NOT NULL "
                    "FROM review_runs ORDER BY id"
                )
            )
            return [(row[0], row[1], row[2]) for row in found]

    async def result(self, delivery_id: str) -> tuple[str, str, int]:
        row = await delivery(self.t.world.factory, delivery_id)
        return row.status, row.result, row.attempts


@pytest.fixture
async def start(
    make_settings: SettingsFactory,
    redis_client: Redis,
    committing_sessions: SessionFactory,
    app_key_file: Path,
) -> AsyncIterator[Callable[..., Any]]:
    """Alice's repository 701: consent given, reviews on, one review a day."""
    closing: list[Any] = []

    async def build(*, app_configured: bool = True) -> Flow:
        github = {
            "github_app_client_id": CLIENT_ID,
            "github_app_private_key_path": app_key_file,
        }
        settings = make_settings(
            **TEST_REDIS_SETTINGS,
            **TEST_DB_SETTINGS,
            **(github if app_configured else {}),
            github_webhook_secret=WEBHOOK_SECRET,
            quota_reviews_per_day=1,
            quota_reviews_per_month=1,
        )
        t = await two_tenants(committing_sessions)
        await t.world.consent().give(t.alice, t.repo_a, accepted_version="v1")
        await t.world.consent().enable_reviews(t.alice, t.repo_a)
        app = create_app(settings)
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        closing.append(lifespan)
        assert_safe_test_redis(app.state.redis)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        )
        closing.append(client)
        return Flow(t, settings, client, redis_client)

    yield build
    for each in reversed(closing):
        await each.__aexit__(None, None, None)


@pytest.fixture
def comments(http_mock: respx.MockRouter) -> respx.Route:
    # The worker looks at the real clock: the token has to outlive it.
    left = utc_now() - NOW + timedelta(hours=1)
    mock_token(http_mock, INSTALLATION_ID, expires_in=left)
    return http_mock.post(COMMENTS).respond(201, json={"id": 1})


async def test_the_event_after_the_last_review_gets_one_comment(
    start: Callable[..., Any], comments: respx.Route, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow: Flow = await start()
    seen: list[Any] = []
    enqueue = JobQueue.enqueue_quota_notice

    async def looking(queue: JobQueue, run_id: int) -> bool:
        # Another connection, so it sees only what is committed.
        seen.append((await flow.result("event-0002"), await flow.runs()))
        return await enqueue(queue, run_id)

    monkeypatch.setattr(JobQueue, "enqueue_quota_notice", looking)

    await flow.send("event-0001")
    await flow.work()
    assert await flow.result("event-0001") == ("processed", "queued", 1)
    assert await flow.runs() == [("event-0001", "queued", False)]
    # An accepted review gets no comment about a quota.
    assert (seen, len(comments.calls)) == ([], 0)

    await flow.send("event-0002", "synchronize")
    await flow.work()
    blocked = ("processed", "quota_blocked", 1)
    assert await flow.result("event-0002") == blocked
    # The delivery and its run were committed before the job was queued, and
    # nothing was claimed yet.
    assert seen == [
        (
            blocked,
            [("event-0001", "queued", False), ("event-0002", "quota_blocked", False)],
        )
    ]
    (call,) = comments.calls
    sent = json.loads(call.request.content)
    assert list(sent) == ["body"]
    assert "Nothing in this pull request was analysed." in sent["body"]
    assert (await flow.runs())[1] == ("event-0002", "quota_blocked", True)

    # GitHub sends the same event again: known, and no second comment.
    assert await flow.send("event-0002", "synchronize") == "duplicate"
    await flow.work()
    assert (len(seen), len(comments.calls)) == (1, 1)

    # The next commit of the same pull request: blocked, and nothing more to say.
    await flow.send("event-0003", "synchronize")
    await flow.work()
    assert await flow.result("event-0003") == blocked
    assert (len(seen), len(comments.calls)) == (2, 1)
    assert (await flow.runs())[2] == ("event-0003", "quota_blocked", False)


@pytest.mark.parametrize(
    ("owner", "method"),
    [(JobQueue, "enqueue_quota_notice"), (RunFollowUp, "run_of")],
    ids=["the queue is down", "the database is down"],
)
async def test_a_failure_after_the_commit_leaves_the_delivery_processed(
    start: Callable[..., Any],
    comments: respx.Route,
    monkeypatch: pytest.MonkeyPatch,
    owner: type,
    method: str,
) -> None:
    flow: Flow = await start()
    await flow.send("event-0001")
    await flow.work()

    async def down(*_: Any) -> None:
        raise ConnectionError(LEAK_MARKER)

    monkeypatch.setattr(owner, method, down)
    # Startup would configure logging again and take the capture away.
    monkeypatch.setattr(worker_module, "configure_logging", lambda *a, **k: None)
    with capture_logs() as logs:
        await flow.send("event-0002")
        await flow.work()

    assert await flow.result("event-0002") == ("processed", "quota_blocked", 1)
    # A comment less. Nothing repeats it, and nothing was claimed.
    assert (await flow.runs())[1] == ("event-0002", "quota_blocked", False)
    assert len(comments.calls) == 0
    (line,) = [x for x in logs if x["event"] == "webhook_follow_up_failed"]
    assert line == {
        "event": "webhook_follow_up_failed",
        "log_level": "warning",
        "delivery_id": "event-0002",
        "error_type": "ConnectionError",
    }
    assert LEAK_MARKER not in str(logs)


async def test_an_accepted_event_gets_to_the_worker_for_reviews(
    start: Callable[..., Any], http_mock: respx.MockRouter
) -> None:
    flow: Flow = await start()
    await flow.send("event-0001")
    await flow.work()

    assert await flow.redis.zcard(REVIEW_QUEUE) == 1
    worker = build_review_worker(flow.settings, burst=True)
    worker.poll_delay_s = 0.02
    try:
        await worker.async_run()
    finally:
        await worker.close()

    # There is nobody who reviews yet, and it says so. Nothing was fetched.
    assert await flow.runs() == [("event-0001", "failed", False)]
    assert await flow.redis.zcard(REVIEW_QUEUE) == 0
    assert len(http_mock.calls) == 0


async def test_without_the_github_app_nobody_comments(
    start: Callable[..., Any], http_mock: respx.MockRouter
) -> None:
    flow: Flow = await start(app_configured=False)
    for delivery_id in ("event-0001", "event-0002"):
        await flow.send(delivery_id)
        await flow.work()

    assert await flow.result("event-0002") == ("processed", "quota_blocked", 1)
    assert await flow.runs() == [
        ("event-0001", "queued", False),
        ("event-0002", "quota_blocked", False),
    ]
    assert len(http_mock.calls) == 0

    ctx: dict[str, Any] = {"settings": flow.settings, "redis": flow.redis}
    await worker_module.startup(ctx)
    try:
        run = await ctx[RUN_FOLLOW_UP].run_of("event-0002")
        assert await post_quota_notice(ctx, run.run_id) == "not_configured"
        assert await ctx[RUN_FOLLOW_UP].run_of("event-9999") is None
    finally:
        await worker_module.shutdown(ctx)


async def test_the_comment_goes_by_the_numbers_the_intake_goes_by(
    start: Callable[..., Any],
) -> None:
    flow: Flow = await start()
    ctx: dict[str, Any] = {"settings": flow.settings, "redis": flow.redis}

    await worker_module.startup(ctx)
    try:
        notice = ctx[QUOTA_NOTICE]
        assert isinstance(notice, QuotaNotice)
        assert notice._defaults == QuotaDefaults(1, 1)
        assert notice._text_version == "v1"
    finally:
        await worker_module.shutdown(ctx)
