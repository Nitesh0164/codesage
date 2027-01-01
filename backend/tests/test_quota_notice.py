"""The comment about a used-up quota: wanted, claimed once, posted once.

Real PostgreSQL, real consent (given and withdrawn through the services), and
GitHub behind a mock. The token comes from a stand-in, so a test can do
something while GitHub is "answering"; one test uses the real one.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import text
from structlog.testing import capture_logs

from app.github.app_auth import GitHubAppAuth
from app.github.app_key import AppPrivateKey
from app.github.client import GitHubAppClient
from app.github.comments import GitHubComments, comment_scope
from app.github.errors import GitHubUnavailableError
from app.github.token_cache import InstallationTokenCache
from app.github.tokens import InstallationToken, TokenScope
from app.jobs.quota_notice import QUOTA_NOTICE, post_quota_notice
from app.repositories import review_intake
from app.repositories.budget_reserve import database_now
from app.repositories.context import SystemContext
from app.repositories.reviews import ReceivedEvent
from app.services.consents import RequestRecord
from app.services.quota_notice import NoticeOutcome, QuotaNotice, notice_text
from app.services.review_quota import QuotaDefaults, QuotaExhausted, accept_run
from support.accounts import SessionFactory
from support.authz import NO_SUCH_ID, TwoTenants, two_tenants
from support.github import API, CLIENT_ID, DUMMY_TOKEN, NOW, mock_token
from support.installations import (
    INSTALLATION_ID,
    LOGIN_MARKER,
    OTHER_INSTALLATION_ID,
    REPO_A,
    REPO_NAME_MARKER,
    at,
    envelope,
    installation_payload,
    repositories_payload,
)

TEST = SystemContext("quota_notice_tests")
REQUEST = RequestRecord(
    method="DELETE", route="/api/v1/repos/{repo_id}/consent", request_id="request-0001"
)
NONE_LEFT = QuotaDefaults(0, 0)


def _url(number: int = 7) -> str:
    return f"{API}/repositories/{REPO_A}/issues/{number}/comments"


class StubAuth:
    """Hands out a token of the scope it is asked for."""

    def __init__(self) -> None:
        self.asked: list[tuple[int, TokenScope]] = []
        self.invalidated: list[int] = []
        # Done while "GitHub" makes the token.
        self.meanwhile: Callable[[], Awaitable[Any]] | None = None

    async def get_installation_token(
        self, installation_id: int, scope: TokenScope
    ) -> InstallationToken:
        self.asked.append((installation_id, scope))
        if self.meanwhile is not None:
            await self.meanwhile()
        return InstallationToken(
            installation_id, scope, SecretStr(DUMMY_TOKEN), NOW + timedelta(hours=1)
        )

    async def invalidate_installation(self, installation_id: int) -> int:
        self.invalidated.append(installation_id)
        return 1


class Scene:
    """Alice's repository 701: consent given, reviews on."""

    def __init__(self, t: TwoTenants) -> None:
        self.t = t
        self.auth = StubAuth()
        self._deliveries = 0

    def service(
        self, defaults: QuotaDefaults = NONE_LEFT, *, auth: Any = None, v: str = "v1"
    ) -> QuotaNotice:
        return QuotaNotice(
            self.t.world.factory,
            auth=self.auth if auth is None else auth,  # type: ignore[arg-type]
            comments=GitHubComments(),
            defaults=defaults,
            text_version=v,
        )

    async def run(self, *, number: int = 7, defaults: QuotaDefaults = NONE_LEFT) -> int:
        """An event of now, accepted or blocked by the real code."""
        self._deliveries += 1
        self.t.world.clock.advance(seconds=1)
        async with self.t.world.factory() as session, session.begin():
            row = (
                await session.execute(
                    text(
                        "SELECT r.installation_id, r.reviews_switch_on_number AS n, "
                        "c.id AS consent FROM repositories r JOIN repo_consents c "
                        "ON c.repository_id = r.id AND c.revoked_at IS NULL "
                        "WHERE r.id = :id"
                    ),
                    {"id": self.t.repo_a},
                )
            ).one()
            accepted = await accept_run(
                session,
                TEST,
                repository_id=self.t.repo_a,
                installation_id=row.installation_id,
                delivery_id=f"d-{self._deliveries}",
                pull_request_number=number,
                event=ReceivedEvent(self.t.world.clock(), row.consent, row.n),
                defaults=defaults,
                now=await database_now(session, TEST),
            )
            return accepted.run_id

    async def claimed(self) -> list[int]:
        async with self.t.world.factory() as session:
            found = await session.execute(
                text(
                    "SELECT id FROM review_runs WHERE notice_claimed_at IS NOT NULL "
                    "ORDER BY id"
                )
            )
            return list(found.scalars())

    async def withdraw(self) -> None:
        await self.t.world.consent().withdraw(
            self.t.alice, self.t.repo_a, request=REQUEST
        )


async def _scene(factory: SessionFactory) -> Scene:
    t = await two_tenants(factory)
    await t.world.consent().give(t.alice, t.repo_a, accepted_version="v1")
    await t.world.consent().enable_reviews(t.alice, t.repo_a)
    return Scene(t)


@pytest.fixture
async def s(session_factory: SessionFactory) -> Scene:
    return await _scene(session_factory)


@pytest.fixture
async def live(committing_sessions: SessionFactory) -> Scene:
    return await _scene(committing_sessions)


@pytest.fixture
def comments(http_mock: respx.MockRouter) -> respx.Route:
    return http_mock.post(_url()).respond(201, json={"id": 1})


# --- The text -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("why", "now", "period", "again"),
    [
        ("day", "2026-12-30T23:59", "for today", "31 December 2026, 00:00 (UTC)"),
        ("day", "2026-12-31T00:00", "for today", "1 January 2027, 00:00 (UTC)"),
        ("month", "2026-12-01T00:00", "this month", "1 January 2027, 00:00 (UTC)"),
        ("month", "2028-01-31T12:00", "this month", "1 February 2028, 00:00 (UTC)"),
    ],
)
def test_the_text_says_when_there_are_reviews_again(
    why: str, now: str, period: str, again: str
) -> None:
    said = notice_text(
        QuotaExhausted(why), datetime.fromisoformat(now).replace(tzinfo=UTC)
    )

    assert period in said
    assert f"available again from {again}" in said
    assert "Nothing in this pull request was analysed." in said


def test_without_any_reviews_no_date_is_promised() -> None:
    said = notice_text(QuotaExhausted.NO_REVIEWS, NOW)

    assert "again" not in said and "20" not in said
    assert "Nothing in this pull request was analysed." in said


@pytest.mark.parametrize("why", list(QuotaExhausted))
def test_the_text_mentions_no_money_and_nobody(why: QuotaExhausted) -> None:
    said = notice_text(why, NOW).lower()

    words = ("$", "usd", "cost", "budget", "pay", "price", "money", "@", "openai")
    for word in words:
        assert word not in said
    assert len(said) < 400


# --- Posting --------------------------------------------------------------------------


async def test_a_blocked_run_gets_one_comment(s: Scene, comments: respx.Route) -> None:
    run = await s.run()

    with capture_logs() as logs:
        assert await s.service().post(run) is NoticeOutcome.POSTED
        # A job that runs twice.
        assert await s.service().post(run) is NoticeOutcome.ALREADY_CLAIMED

    (call,) = comments.calls
    assert json.loads(call.request.content) == {
        "body": notice_text(QuotaExhausted.NO_REVIEWS, NOW)
    }
    assert s.auth.asked[0] == (INSTALLATION_ID, comment_scope(REPO_A))
    assert await s.claimed() == [run]
    shown = repr(logs) + call.request.content.decode()
    for secret in (DUMMY_TOKEN, LOGIN_MARKER, REPO_NAME_MARKER):
        assert secret not in shown
    assert "analysed" not in repr(logs)


async def test_the_comment_says_which_limit_was_reached(
    s: Scene, comments: respx.Route
) -> None:
    one_a_day = QuotaDefaults(1, 5)
    await s.run(defaults=one_a_day)
    run = await s.run(defaults=one_a_day)

    assert await s.service(one_a_day).post(run) is NoticeOutcome.POSTED

    assert "reviews for today" in json.loads(comments.calls[0].request.content)["body"]


async def test_the_real_token_is_limited_to_the_repository(
    s: Scene,
    comments: respx.Route,
    http_mock: respx.MockRouter,
    redis_client: Redis,
    app_private_key: AppPrivateKey,
) -> None:
    token = mock_token(http_mock, INSTALLATION_ID)
    auth = GitHubAppAuth(
        client_id=CLIENT_ID,
        private_key=app_private_key,
        cache=InstallationTokenCache(redis_client),
        client=GitHubAppClient(),
        clock=lambda: NOW,
    )

    outcome = await s.service(auth=auth).post(await s.run())

    assert outcome is NoticeOutcome.POSTED
    assert json.loads(token.calls[0].request.content) == {
        "repository_ids": [REPO_A],
        "permissions": {"pull_requests": "write"},
    }
    sent = comments.calls[0].request.headers["authorization"]
    assert sent == f"Bearer {DUMMY_TOKEN}"


async def test_a_busy_pull_request_gets_one_comment_a_day(
    s: Scene, comments: respx.Route, http_mock: respx.MockRouter
) -> None:
    other = http_mock.post(_url(8)).respond(201, json={"id": 2})
    runs = [await s.run() for _ in range(3)]

    assert [await s.service().post(run) for run in runs] == [
        NoticeOutcome.POSTED,
        NoticeOutcome.ALREADY_CLAIMED,
        NoticeOutcome.ALREADY_CLAIMED,
    ]
    assert comments.call_count == 1
    # Another pull request has one of its own.
    assert await s.service().post(await s.run(number=8)) is NoticeOutcome.POSTED
    assert other.call_count == 1

    # The next day: a new run may, the one that had its comment may not.
    await s.t.world.execute(
        "UPDATE review_runs SET notice_claimed_at = notice_claimed_at "
        "- interval '1 day' WHERE notice_claimed_at IS NOT NULL"
    )
    assert await s.service().post(runs[0]) is NoticeOutcome.ALREADY_CLAIMED
    assert await s.service().post(runs[1]) is NoticeOutcome.POSTED


async def test_the_day_of_a_claim_ends_at_midnight_utc(s: Scene) -> None:
    runs = [await s.run() for _ in range(3)]
    last = datetime(2026, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)
    moments = [last, last - timedelta(hours=23), last + timedelta(microseconds=1)]
    claims = []
    for run, moment in zip(runs, moments, strict=True):
        async with s.t.world.factory() as session, session.begin():
            target = await review_intake.notice_target(
                session, TEST, run, current_version="v1"
            )
            assert target is not None
            claims.append(
                await review_intake.claim_notice(session, TEST, target, now=moment)
            )

    assert claims == [True, False, True]


# --- Not wanted (any more) ------------------------------------------------------------


async def _off(s: Scene) -> None:
    await s.t.world.consent().disable_reviews(s.t.alice, s.t.repo_a)


async def _off_and_on(s: Scene) -> None:
    await _off(s)
    s.t.world.clock.advance(seconds=1)
    await s.t.world.consent().enable_reviews(s.t.alice, s.t.repo_a)


async def _consent_again(s: Scene) -> None:
    await s.withdraw()
    s.t.world.clock.advance(seconds=1)
    await s.t.world.consent().give(s.t.alice, s.t.repo_a, accepted_version="v1")
    await s.t.world.consent().enable_reviews(s.t.alice, s.t.repo_a)


async def _suspend(s: Scene) -> None:
    await s.t.world.events().on_installation(
        envelope("installation", "suspend", at(5)),
        installation_payload("suspend", at(5), suspended_at=at(5)),
    )


async def _transfer(s: Scene) -> None:
    await s.t.world.events().on_installation_repositories(
        envelope(
            "installation_repositories",
            "added",
            at(5),
            installation_id=OTHER_INSTALLATION_ID,
        ),
        repositories_payload(
            "added", at(5), REPO_A, installation_id=OTHER_INSTALLATION_ID
        ),
    )


ENDINGS = [Scene.withdraw, _off, _off_and_on, _consent_again, _suspend, _transfer]


@pytest.mark.parametrize("meanwhile", [False, True], ids=["before", "meanwhile"])
@pytest.mark.parametrize("ending", ENDINGS, ids=lambda f: f.__name__)
async def test_no_comment_once_what_allowed_it_has_ended(
    s: Scene,
    comments: respx.Route,
    ending: Callable[[Scene], Awaitable[None]],
    meanwhile: bool,
) -> None:
    run = await s.run()
    if meanwhile:
        # While GitHub makes the token.
        s.auth.meanwhile = lambda: ending(s)
    else:
        await ending(s)

    assert await s.service().post(run) is NoticeOutcome.NOT_ALLOWED

    assert len(s.auth.asked) == int(meanwhile)
    assert comments.call_count == 0
    assert await s.claimed() == []


async def test_only_a_blocked_run_gets_a_comment(
    s: Scene, comments: respx.Route
) -> None:
    accepted = await s.run(defaults=QuotaDefaults(5, 5))

    assert await s.service().post(accepted) is NoticeOutcome.NOT_ALLOWED
    assert await s.service().post(NO_SUCH_ID) is NoticeOutcome.NOT_ALLOWED
    # A text that is not the current one.
    blocked = await s.run()
    assert await s.service(v="v2").post(blocked) is NoticeOutcome.NOT_ALLOWED
    assert comments.call_count == 0


async def test_no_comment_if_there_are_reviews_again(
    s: Scene, comments: respx.Route
) -> None:
    run = await s.run()

    outcome = await s.service(QuotaDefaults(1, 1)).post(run)

    assert outcome is NoticeOutcome.NOT_NEEDED
    assert comments.call_count == 0
    assert await s.claimed() == []


# --- GitHub fails ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(401),
        httpx.Response(403),
        httpx.Response(404),
        httpx.Response(500),
        httpx.ReadTimeout("x"),
        httpx.ConnectError("x"),
    ],
    ids=lambda a: str(getattr(a, "status_code", type(a).__name__)),
)
async def test_after_a_failure_it_is_not_tried_again(
    s: Scene, http_mock: respx.MockRouter, answer: httpx.Response | Exception
) -> None:
    route = http_mock.post(_url()).mock(side_effect=[answer])
    run, next_run = await s.run(), await s.run()

    assert await s.service().post(run) is NoticeOutcome.UNCERTAIN

    # Claimed before the request, and it stays so: also for the next push.
    assert await s.claimed() == [run]
    assert await s.service().post(run) is NoticeOutcome.ALREADY_CLAIMED
    assert await s.service().post(next_run) is NoticeOutcome.ALREADY_CLAIMED
    assert route.call_count == 1
    rejected = isinstance(answer, httpx.Response) and answer.status_code == 401
    assert s.auth.invalidated == ([INSTALLATION_ID] if rejected else [])


async def test_without_a_token_nothing_is_claimed(
    s: Scene, comments: respx.Route
) -> None:
    async def down() -> None:
        raise GitHubUnavailableError("timeout")

    run = await s.run()
    s.auth.meanwhile = down
    assert await s.service().post(run) is NoticeOutcome.NO_TOKEN
    assert await s.claimed() == []

    s.auth.meanwhile = None
    assert await s.service().post(run) is NoticeOutcome.POSTED


# --- Two workers ----------------------------------------------------------------------


@pytest.mark.parametrize("same_run", [True, False])
async def test_of_two_workers_one_posts(
    live: Scene, comments: respx.Route, same_run: bool
) -> None:
    first = await live.run()
    second = first if same_run else await live.run()
    factory = live.t.world.factory

    async with factory() as holding, holding.begin():
        target = await review_intake.notice_target(
            holding, TEST, first, current_version="v1"
        )
        assert target is not None
        await review_intake.take_notice_turn(holding, TEST, target)
        tasks = [
            asyncio.create_task(live.service().post(run)) for run in (first, second)
        ]
        # Both have passed the first question and have a token.
        for _ in range(400):
            async with factory() as asking:
                waiting = await asking.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = "
                        "current_database() AND cardinality(pg_blocking_pids(pid)) > 0"
                    )
                )
            if waiting == 2:
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("nobody waited")
        assert comments.call_count == 0

    outcomes = await asyncio.wait_for(asyncio.gather(*tasks), 20)
    assert sorted(outcomes) == [NoticeOutcome.ALREADY_CLAIMED, NoticeOutcome.POSTED]
    assert comments.call_count == 1


async def test_the_claim_is_committed_before_the_request(
    live: Scene, http_mock: respx.MockRouter
) -> None:
    run = await live.run()
    seen: list[list[int]] = []

    async def answer(_request: httpx.Request) -> httpx.Response:
        # From another connection: only what is committed shows.
        seen.append(await live.claimed())
        return httpx.Response(201, json={"id": 1})

    http_mock.post(_url()).mock(side_effect=answer)

    assert await live.service().post(run) is NoticeOutcome.POSTED
    assert seen == [[run]]


# --- The job --------------------------------------------------------------------------


@pytest.mark.parametrize("run_id", [None, True, "1", 0, -1, 1.0, 2**63])
async def test_the_job_refuses_what_is_no_id(run_id: Any) -> None:
    assert await post_quota_notice({QUOTA_NOTICE: None}, run_id) == "invalid"


async def test_the_job_without_a_configured_app_does_nothing() -> None:
    assert await post_quota_notice({QUOTA_NOTICE: None}, 1) == "not_configured"


async def test_the_job_returns_the_outcome_and_hides_an_error(
    s: Scene, comments: respx.Route
) -> None:
    run = await s.run()
    assert await post_quota_notice({QUOTA_NOTICE: s.service()}, run) == "posted"

    async def broken() -> None:
        raise RuntimeError("leak-marker")

    s.auth.meanwhile = broken
    with capture_logs() as logs:
        again = await post_quota_notice({QUOTA_NOTICE: s.service()}, await s.run())
    assert again == "error"
    assert logs == [
        {
            "event": "quota_notice_job_error",
            "log_level": "error",
            "review_run_id": run + 1,
            "error_type": "RuntimeError",
        }
    ]
