"""GitHub's rate limits: recognised, remembered, and never mistaken for a no."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from structlog.testing import capture_logs

from app.github import rate_limit
from app.github.client import GitHubAppClient
from app.github.comments import GitHubComments, comment_scope
from app.github.errors import (
    GitHubUnavailableError,
    InstallationAccessDeniedError,
    PermissionEndedError,
    UserRequestRefusedError,
)
from app.github.pulls import GitHubPulls, pull_scope
from app.github.rate_limit import (
    APP,
    DEFAULT_SECONDS,
    KEY_PREFIX,
    MAX_SECONDS,
    MAX_WAIT_SECONDS,
    PAUSE_SECONDS,
    Limit,
    RateLimits,
    Refused,
    installation,
    read_again,
    refused_by,
    stop_at_errors,
    user,
)
from app.github.reviews import GitHubReviews, check_scope, review_scope
from app.github.tokens import UNRESTRICTED, InstallationToken, TokenScope
from app.github.user_api import GitHubUserClient, RequestBudget
from app.review.render import CheckResult, Conclusion
from support.github import API, DUMMY_TOKEN, NOW

REPOSITORY, NUMBER = 701, 12
ROOT = f"{API}/repositories/{REPOSITORY}"
SECONDARY = (
    "You have exceeded a secondary rate limit. Please wait a few minutes before you"
    " try again."
)
NO = "Resource not accessible by integration"


class FakeRedis:
    """As much of Redis as is asked here. Time does not pass."""

    def __init__(self) -> None:
        self.entries: dict[str, int] = {}
        self.asked = 0
        self.error: Exception | None = None
        self.hangs = False

    async def _ask(self) -> None:
        self.asked += 1
        if self.hangs:
            await asyncio.sleep(60)
        if self.error is not None:
            raise self.error

    async def ttl(self, key: str) -> int:
        await self._ask()
        return self.entries.get(key, -2)

    async def set(self, key: str, value: str, *, ex: int, nx: bool) -> bool | None:
        await self._ask()
        assert (value, nx) == ("1", True)
        if key in self.entries:
            return None
        self.entries[key] = ex
        return True

    async def expire(self, key: str, seconds: int, *, gt: bool) -> bool:
        assert gt
        longer = seconds > self.entries[key]
        if longer:
            self.entries[key] = seconds
        return longer


@pytest.fixture
def redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def limits(redis: FakeRedis) -> RateLimits:
    made: Any = redis
    return RateLimits(made)


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Waiting takes no time here, and is written down."""
    waited: list[float] = []

    class Clock:
        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

        async def sleep(self, seconds: float) -> None:
            waited.append(seconds)

    monkeypatch.setattr(rate_limit, "asyncio", Clock())
    return waited


# --- A limit or a no ------------------------------------------------------------------


async def refusal(
    status: int, headers: dict[str, str] | None = None, content: bytes = b""
) -> Refused | None:
    async def pieces() -> Any:
        for start in range(0, len(content), 1_000):
            yield content[start : start + 1_000]

    response = httpx.Response(status, headers=headers, content=pieces())
    try:
        await stop_at_errors(response)
    except Refused as refused:
        assert "limit" not in str(refused)
        return refused
    return None


def says(message: object) -> bytes:
    return json.dumps({"message": message}).encode()


@pytest.mark.parametrize(
    ("status", "headers", "content"),
    [
        (429, {}, b""),
        (429, {}, says(NO)),
        (403, {"retry-after": "30"}, b""),
        (403, {"x-ratelimit-remaining": "0"}, says(NO)),
        (403, {"x-ratelimit-remaining": "4999"}, says(SECONDARY)),
        (403, {}, says("API rate limit exceeded for installation ID 1.")),
    ],
)
async def test_a_limit(status: int, headers: dict[str, str], content: bytes) -> None:
    refused = await refusal(status, headers, content)
    assert refused is not None
    assert refused.limit is not None
    error = refused.unavailable()
    assert error is not None
    assert error.reason == "rate limited"


@pytest.mark.parametrize(
    ("status", "headers", "content"),
    [
        (403, {}, b""),
        (403, {"x-ratelimit-remaining": "1"}, says(NO)),
        (403, {"x-ratelimit-remaining": "00"}, says(NO)),
        (403, {}, says(f"{NO}. {SECONDARY}")),
        (403, {}, says([SECONDARY])),
        (403, {}, json.dumps([SECONDARY]).encode()),
        (403, {}, json.dumps({"error": SECONDARY}).encode()),
        (403, {}, b"<html>" + SECONDARY.encode()),
        (403, {}, b"\xff"),
        (403, {}, b"[" * 4_000),
        # Too long to be one of GitHub's.
        (403, {}, says(SECONDARY + "x" * 5_000)),
        # Whatever stands in there: these are no limits.
        (404, {"retry-after": "30", "x-ratelimit-remaining": "0"}, says(SECONDARY)),
        (401, {"retry-after": "30"}, says(SECONDARY)),
        (422, {"x-ratelimit-remaining": "0"}, says(SECONDARY)),
    ],
)
async def test_a_no_stays_a_no(
    status: int, headers: dict[str, str], content: bytes
) -> None:
    refused = await refusal(status, headers, content)
    assert refused is not None
    assert (refused.status, refused.limit) == (status, None)
    assert refused.unavailable() is None


async def test_what_is_no_error_goes_through() -> None:
    assert await refusal(200, {"x-ratelimit-remaining": "0"}) is None
    assert await refusal(302) is None


async def test_an_error_of_github_is_neither() -> None:
    refused = await refusal(503, {"retry-after": "30"})
    assert refused is not None
    assert refused.limit is None
    error = refused.unavailable()
    assert error is not None
    assert error.reason == "HTTP 503"


async def test_a_message_that_never_comes_says_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rate_limit, "_ERROR_TIMEOUT_SECONDS", 0.01)

    async def hangs() -> Any:
        await asyncio.sleep(60)
        yield b""

    with pytest.raises(Refused) as caught:
        await stop_at_errors(httpx.Response(403, content=hangs()))
    assert caught.value.limit is None


_IN_A_MINUTE = "1800000060"


@pytest.mark.parametrize(
    ("headers", "seconds"),
    [
        ({"retry-after": "30"}, 30),
        ({"retry-after": "0"}, 0),
        ({"retry-after": "3600"}, MAX_SECONDS),
        ({"retry-after": "30", "x-ratelimit-reset": _IN_A_MINUTE}, 30),
        ({"x-ratelimit-reset": _IN_A_MINUTE}, 60),
        ({"x-ratelimit-reset": "1000"}, 0),
        # Broken, or far too long: then it was not said.
        ({"retry-after": "3601"}, None),
        ({"retry-after": "9" * 400}, None),
        ({"retry-after": "-5"}, None),
        ({"retry-after": "1.5"}, None),
        ({"retry-after": "Fri, 01 Jan 2027 00:00:00 GMT"}, None),
        ({"retry-after": "soon", "x-ratelimit-reset": _IN_A_MINUTE}, 60),
        ({"x-ratelimit-reset": "4102444800"}, None),
        ({"x-ratelimit-reset": "1800000060000"}, None),
        ({}, None),
    ],
)
async def test_how_long(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str], seconds: int | None
) -> None:
    now = NOW + timedelta(seconds=1_800_000_000 - NOW.timestamp())
    monkeypatch.setattr(rate_limit, "utc_now", lambda: now)
    refused = await refusal(429, headers)
    assert refused is not None
    assert refused.limit == Limit(seconds)


def test_only_our_own_error_is_found_behind_another_one() -> None:
    ours, other = Refused(403, None), LookupError()
    other.__cause__ = ours
    assert refused_by(other) is ours
    assert refused_by(LookupError()) is None
    assert refused_by(ours) is None


# --- The memory -----------------------------------------------------------------------


def limited(seconds: int | None) -> Refused:
    return Refused(403, Limit(seconds))


async def test_who_was_told_to_wait_is_not_let_through(limits: RateLimits) -> None:
    await limits.ask_first("a")
    await limits.remember("a", limited(30))
    with pytest.raises(GitHubUnavailableError) as caught:
        await limits.ask_first("a", may_wait=True)
    assert (caught.value.reason, caught.value.retry_after_seconds) == (
        "rate limited",
        30,
    )
    # Nobody else has to wait for it.
    await limits.ask_first("b")


@pytest.mark.parametrize("refused", [None, Refused(403, None), Refused(500, None)])
async def test_everything_else_is_not_remembered(
    limits: RateLimits, redis: FakeRedis, refused: Refused | None
) -> None:
    await limits.remember("a", refused)
    assert redis.asked == 0


@pytest.mark.parametrize(("said", "kept"), [(None, DEFAULT_SECONDS), (0, 1), (7, 7)])
async def test_how_long_it_is_kept(
    limits: RateLimits, redis: FakeRedis, said: int | None, kept: int
) -> None:
    await limits.remember("a", limited(said))
    assert redis.entries == {f"{KEY_PREFIX}:a": kept}


async def test_the_longer_of_two_limits_counts(
    limits: RateLimits, redis: FakeRedis
) -> None:
    for seconds, kept in ((30, 30), (10, 30), (90, 90)):
        await limits.remember("a", limited(seconds))
        assert redis.entries == {f"{KEY_PREFIX}:a": kept}


@pytest.mark.parametrize("ttl", [-2, -1, 0, MAX_SECONDS + 1, 10**9])
async def test_an_entry_that_is_none_of_ours_stops_nobody(
    limits: RateLimits, redis: FakeRedis, ttl: int
) -> None:
    redis.entries[f"{KEY_PREFIX}:a"] = ttl
    await limits.ask_first("a")


async def test_reading_waits_for_a_few_seconds_and_nothing_else_does(
    limits: RateLimits, slept: list[float]
) -> None:
    await limits.remember("a", limited(MAX_WAIT_SECONDS))
    await limits.ask_first("a", may_wait=True)
    assert slept == [MAX_WAIT_SECONDS]
    with pytest.raises(GitHubUnavailableError):
        await limits.ask_first("a")
    await limits.remember("b", limited(MAX_WAIT_SECONDS + 1))
    with pytest.raises(GitHubUnavailableError):
        await limits.ask_first("b", may_wait=True)
    assert len(slept) == 1


@pytest.mark.parametrize("error", [RedisConnectionError("x"), OSError("x"), None])
async def test_without_redis_it_goes_on_and_does_not_ask_every_time(
    monkeypatch: pytest.MonkeyPatch, redis: FakeRedis, error: Exception | None
) -> None:
    monkeypatch.setattr(rate_limit, "REDIS_TIMEOUT_SECONDS", 0.01)
    redis.error, redis.hangs = error, error is None
    now = [100.0]
    made: Any = redis
    limits = RateLimits(made, timer=lambda: now[0])
    with capture_logs() as logs:
        await limits.ask_first("a")
        await limits.remember("a", limited(30))
        await limits.ask_first("a")
    assert redis.asked == 1
    assert [one["event"] for one in logs].count("github_limits_unknown") == 1

    redis.error, redis.hangs = None, False
    now[0] += PAUSE_SECONDS
    await limits.remember("a", limited(30))
    with pytest.raises(GitHubUnavailableError):
        await limits.ask_first("a")


async def test_without_a_memory_nothing_is_remembered() -> None:
    limits = RateLimits()
    await limits.remember("a", limited(30))
    await limits.ask_first("a")


async def test_no_token_is_in_a_key_or_a_log(
    limits: RateLimits, redis: FakeRedis
) -> None:
    who = user(SecretStr(DUMMY_TOKEN))
    assert who == user(SecretStr(DUMMY_TOKEN)) != user(SecretStr("other"))
    with capture_logs() as logs:
        await limits.remember(who, limited(30))
    assert DUMMY_TOKEN not in repr(redis.entries) + repr(logs)
    assert who.partition(":")[2] not in repr(logs)
    assert logs[0]["kind"] == "user"


# --- Reading once more ----------------------------------------------------------------


@pytest.mark.parametrize(("said", "waits"), [(0, 1), (2, 2), (MAX_WAIT_SECONDS, 5)])
async def test_read_again_once(slept: list[float], said: int, waits: int) -> None:
    answers: list[Any] = [GitHubUnavailableError("rate limited", said), "x"]

    async def read() -> str:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return str(answer)

    assert await read_again(read) == "x"
    assert slept == [waits]


async def test_read_again_is_not_read_for_ever(slept: list[float]) -> None:
    calls = []

    async def read() -> None:
        calls.append(1)
        raise GitHubUnavailableError("rate limited", 1)

    with pytest.raises(GitHubUnavailableError) as caught:
        await read_again(read)
    assert (len(calls), len(slept)) == (2, 1)
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "error",
    [
        GitHubUnavailableError("rate limited", MAX_WAIT_SECONDS + 1),
        GitHubUnavailableError("rate limited"),
        GitHubUnavailableError("timeout", 1),
        InstallationAccessDeniedError(42, 403),
    ],
)
async def test_everything_else_is_not_read_again(
    slept: list[float], error: Exception
) -> None:
    calls = []

    async def read() -> None:
        calls.append(1)
        raise error

    with pytest.raises(type(error)):
        await read_again(read)
    assert (len(calls), slept) == (1, [])


# --- Every client ---------------------------------------------------------------------


def token(scope: TokenScope) -> InstallationToken:
    return InstallationToken(
        42, scope, SecretStr(DUMMY_TOKEN), NOW + timedelta(hours=1)
    )


async def _yes() -> bool:
    return True


async def read_pull(limits: RateLimits, allowed: Any = _yes) -> None:
    await GitHubPulls(limits=limits).get_pull(
        token(pull_scope(REPOSITORY)),
        github_repository_id=REPOSITORY,
        number=NUMBER,
        still_allowed=allowed,
    )


async def read_summary(limits: RateLimits, allowed: Any = _yes) -> None:
    await GitHubReviews(limits=limits).find_summary(
        token(review_scope(REPOSITORY)),
        github_repository_id=REPOSITORY,
        number=NUMBER,
        app_id=33,
        still_allowed=allowed,
    )


async def write_check(limits: RateLimits) -> None:
    await GitHubReviews(limits=limits).create_check(
        token(check_scope(REPOSITORY)),
        github_repository_id=REPOSITORY,
        commit_sha="a" * 40,
        result=CheckResult(Conclusion.NEUTRAL, "t", "s"),
        still_allowed=_yes,
    )


async def write_comment(limits: RateLimits) -> None:
    await GitHubComments(limits=limits).create_comment(
        token(comment_scope(REPOSITORY)),
        github_repository_id=REPOSITORY,
        pull_request_number=NUMBER,
        body="x",
    )


async def get_token(limits: RateLimits) -> None:
    await GitHubAppClient(limits=limits).create_installation_token(
        "a.b.c", 42, UNRESTRICTED, NOW
    )


async def list_as_user(limits: RateLimits) -> None:
    await GitHubUserClient(limits=limits).list_installation_repositories(
        SecretStr(DUMMY_TOKEN), 42, RequestBudget(5, 60)
    )


Ask = Callable[[RateLimits], Awaitable[None]]
DENIED = InstallationAccessDeniedError
CLIENTS: dict[str, tuple[Ask, str, str, str, type[Exception]]] = {
    "pulls": (read_pull, "GET", f"{ROOT}/pulls/{NUMBER}", installation(42), DENIED),
    "reviews": (
        read_summary,
        "GET",
        f"{ROOT}/issues/{NUMBER}/comments",
        installation(42),
        DENIED,
    ),
    "checks": (write_check, "POST", f"{ROOT}/check-runs", installation(42), DENIED),
    "comments": (
        write_comment,
        "POST",
        f"{ROOT}/issues/{NUMBER}/comments",
        installation(42),
        DENIED,
    ),
    "app": (
        get_token,
        "POST",
        f"{API}/app/installations/42/access_tokens",
        APP,
        DENIED,
    ),
    "user": (
        list_as_user,
        "GET",
        f"{API}/user/installations/42/repositories",
        user(SecretStr(DUMMY_TOKEN)),
        UserRequestRefusedError,
    ),
}
READS = ("pulls", "reviews")


@pytest.mark.parametrize("name", CLIENTS)
async def test_every_client_remembers_a_limit_and_then_does_not_ask(
    http_mock: respx.MockRouter, limits: RateLimits, redis: FakeRedis, name: str
) -> None:
    ask, method, url, who, _ = CLIENTS[name]
    # Without any header, as GitHub's secondary limits can be.
    route = http_mock.request(method, url).respond(403, json={"message": SECONDARY})
    for _ in range(2):
        with pytest.raises(GitHubUnavailableError, match="rate limited") as caught:
            await ask(limits)
        assert caught.value.__context__ is None
    assert caught.value.retry_after_seconds == DEFAULT_SECONDS
    assert route.call_count == 1
    assert redis.entries == {f"{KEY_PREFIX}:{who}": DEFAULT_SECONDS}


@pytest.mark.parametrize("name", CLIENTS)
async def test_for_every_client_a_no_is_a_no_and_leaves_nothing(
    http_mock: respx.MockRouter, limits: RateLimits, redis: FakeRedis, name: str
) -> None:
    ask, method, url, _, error = CLIENTS[name]
    headers = {"x-ratelimit-remaining": "4999", "x-ratelimit-reset": "1"}
    http_mock.request(method, url).respond(403, headers=headers, json={"message": NO})
    with pytest.raises(error) as caught:
        await ask(limits)
    assert type(caught.value) is error
    assert redis.entries == {}


@pytest.mark.parametrize("name", CLIENTS)
async def test_a_limit_one_client_meets_is_respected_by_the_others(
    http_mock: respx.MockRouter, limits: RateLimits, name: str
) -> None:
    """By those that GitHub counts together, and by nobody else."""
    ask, method, url, who, _ = CLIENTS[name]
    http_mock.request(method, url).respond(429, headers={"retry-after": "60"})
    with pytest.raises(GitHubUnavailableError):
        await ask(limits)
    for other, (ask_other, method, url, counted_for, error) in CLIENTS.items():
        if other == name:
            continue
        route = http_mock.request(method, url).respond(403, json={"message": NO})
        together = counted_for == who
        with pytest.raises(GitHubUnavailableError if together else error):
            await ask_other(limits)
        assert route.called != together


async def test_an_odd_answer_to_a_user_is_neither_a_no_nor_a_limit(
    http_mock: respx.MockRouter, limits: RateLimits, redis: FakeRedis
) -> None:
    ask, method, url, _, _ = CLIENTS["user"]
    http_mock.request(method, url).respond(422)
    with pytest.raises(GitHubUnavailableError, match="HTTP 422"):
        await ask(limits)
    assert redis.entries == {}


@pytest.mark.parametrize("name", CLIENTS)
async def test_only_reading_is_tried_again(
    http_mock: respx.MockRouter, limits: RateLimits, slept: list[float], name: str
) -> None:
    ask, method, url, _, _ = CLIENTS[name]
    route = http_mock.request(method, url).respond(429, headers={"retry-after": "2"})
    with pytest.raises(GitHubUnavailableError, match="rate limited"):
        await ask(limits)
    assert route.call_count == (2 if name in READS else 1)
    assert bool(slept) == (name in READS)


@pytest.mark.parametrize("read", [read_pull, read_summary])
async def test_the_permission_is_asked_after_the_waiting(
    http_mock: respx.MockRouter, limits: RateLimits, slept: list[float], read: Any
) -> None:
    async def no_longer() -> bool:
        return not slept

    await limits.remember(installation(42), limited(3))
    with pytest.raises(PermissionEndedError):
        await read(limits, no_longer)
    assert slept == [3]
    assert not http_mock.calls


# --- With a real Redis ----------------------------------------------------------------


async def test_two_processes_share_what_github_said(redis_client: Redis) -> None:
    one, other = RateLimits(redis_client), RateLimits(redis_client)
    await one.ask_first(APP)
    for seconds in (30, 10, 90, 20):
        await one.remember(APP, limited(seconds))
    with pytest.raises(GitHubUnavailableError) as caught:
        await other.ask_first(APP)
    left = caught.value.retry_after_seconds
    assert left is not None
    assert 80 <= left <= 90
    await other.ask_first(installation(42))


async def test_it_is_over_by_itself(redis_client: Redis) -> None:
    limits = RateLimits(redis_client)
    await limits.remember(APP, limited(1))
    await asyncio.sleep(1.1)
    await limits.ask_first(APP)
    assert await redis_client.keys("*") == []
