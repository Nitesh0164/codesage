"""Publishing a review as the App (``app.github.reviews``). GitHub is mocked."""

import gzip
import json
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr
from structlog.testing import capture_logs

from app.github import reviews
from app.github.errors import (
    GitHubAppAuthenticationError,
    GitHubAppError,
    GitHubUnavailableError,
    InstallationAccessDeniedError,
    ListingTooLargeError,
    PermissionEndedError,
)
from app.github.rate_limit import RateLimits
from app.github.reviews import (
    AlreadyShown,
    GitHubReviews,
    OwnCheck,
    OwnSummary,
    PublishUnknownError,
    check_scope,
    review_scope,
)
from app.github.tokens import UNRESTRICTED, InstallationToken, TokenScope
from app.review.render import CheckResult, Conclusion, InlineComment, Review
from support.github import API, DUMMY_TOKEN, NOW

REPOSITORY, NUMBER, APP, BOT = 701, 12, 33, 9001
ROOT = f"{API}/repositories/{REPOSITORY}"
REVIEWS = f"{ROOT}/pulls/{NUMBER}/reviews"
ON_LINES = f"{ROOT}/pulls/{NUMBER}/comments"
COMMENTS = f"{ROOT}/issues/{NUMBER}/comments"
CHECKS = f"{ROOT}/check-runs"
HEAD = "a" * 40
MARK = "leak-marker"
SUMMARY = f"<!-- codesage:summary:v1 -->\n{MARK}"
PRINT_A, PRINT_B = "a1" * 32, "b2" * 32
REVIEW = Review(
    HEAD,
    f"body {MARK}",
    (
        InlineComment("src/a.py", 7, 4, f"one {MARK}"),
        InlineComment("src/b.py", 2, None, f"two {MARK}"),
    ),
)
RESULT = CheckResult(Conclusion.NEUTRAL, "1 finding", f"summary {MARK}")
WHERE: dict[str, Any] = {"github_repository_id": REPOSITORY, "number": NUMBER}


def _token(scope: TokenScope) -> InstallationToken:
    return InstallationToken(
        installation_id=42,
        scope=scope,
        token=SecretStr(DUMMY_TOKEN),
        expires_at=NOW + timedelta(hours=1),
    )


async def _yes() -> bool:
    return True


def _ask(name: str, scope: TokenScope | None = None, **changes: Any) -> Awaitable[Any]:
    """One method of the client with everything it needs."""
    for_checks = {"github_repository_id": REPOSITORY}
    wants: dict[str, dict[str, Any]] = {
        "create_review": {**WHERE, "review": REVIEW},
        "find_summary": {**WHERE, "app_id": APP},
        "put_summary": {**WHERE, "app_id": APP, "body": SUMMARY},
        "shown_fingerprints": {**WHERE, "bot_user_id": BOT},
        "create_check": {**for_checks, "commit_sha": HEAD, "result": RESULT},
        "update_check": {**for_checks, "check_run_id": 5, "result": RESULT},
    }
    own = check_scope if name.endswith("check") else review_scope
    values = {"still_allowed": _yes, **wants[name], **changes}
    client = GitHubReviews(answer_timeout_seconds=changes.pop("_timeout", 30.0))
    values.pop("_timeout", None)
    method: Callable[..., Awaitable[Any]] = getattr(client, name)
    return method(_token(scope or own(REPOSITORY)), **values)


METHODS = (
    "create_review",
    "find_summary",
    "put_summary",
    "shown_fingerprints",
    "create_check",
    "update_check",
)


def _comment(number: int = 1, **changes: Any) -> dict[str, Any]:
    return {
        "id": number,
        "user": {"id": BOT, "type": "Bot", "login": MARK},
        "body": SUMMARY,
        "performed_via_github_app": {"id": APP, "name": MARK},
        **changes,
    }


def _on_line(mark: str, **changes: Any) -> dict[str, Any]:
    body = f"text\n\n<!-- codesage:finding:v1:{mark} -->"
    return {"id": 1, "user": {"id": BOT, "type": "Bot"}, "body": body, **changes}


def _check() -> dict[str, Any]:
    return {"id": 5, "app": {"id": APP}, "name": "CodeSage"}


def _sent(route: respx.Route) -> Any:
    (call,) = route.calls
    headers = call.request.headers
    assert headers["authorization"] == f"Bearer {DUMMY_TOKEN}"
    assert headers["accept-encoding"] == "identity"
    return json.loads(call.request.content)


class Body(httpx.AsyncByteStream):
    """An answer in pieces that knows how much of it was read."""

    def __init__(self, piece: bytes, times: int, error: Exception | None = None):
        self.piece, self.times, self.error = piece, times, error
        self.sent = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self.times):
            self.sent += 1
            yield self.piece
        if self.error is not None:
            raise self.error

    async def aclose(self) -> None:
        self.closed = True


# --- The credentials ------------------------------------------------------------------


def test_each_scope_is_one_repository_and_one_permission() -> None:
    assert review_scope(REPOSITORY).request_body() == {
        "repository_ids": [REPOSITORY],
        "permissions": {"pull_requests": "write"},
    }
    assert check_scope(REPOSITORY).request_body() == {
        "repository_ids": [REPOSITORY],
        "permissions": {"checks": "write"},
    }


@pytest.mark.parametrize("name", METHODS)
async def test_a_token_for_anything_else_is_not_sent(
    http_mock: respx.MockRouter, name: str
) -> None:
    both = {"pull_requests": "write", "checks": "write"}
    other = review_scope if name.endswith("check") else check_scope
    for scope in (
        UNRESTRICTED,
        other(REPOSITORY),
        review_scope(REPOSITORY + 1),
        check_scope(REPOSITORY + 1),
        TokenScope.of([REPOSITORY], both),
        TokenScope.of(None, {"pull_requests": "write"}),
        TokenScope.of(None, {"checks": "write"}),
    ):
        with pytest.raises(ValueError, match="not limited to this"):
            await _ask(name, scope)
    assert not http_mock.calls


@pytest.mark.parametrize("number", [0, -1, True, "12", "12/../../x"])
@pytest.mark.parametrize(
    ("name", "field"),
    [
        ("create_review", "number"),
        ("find_summary", "number"),
        ("find_summary", "app_id"),
        ("put_summary", "number"),
        ("put_summary", "app_id"),
        ("shown_fingerprints", "number"),
        ("shown_fingerprints", "bot_user_id"),
        ("update_check", "check_run_id"),
    ],
)
async def test_only_a_number_is_a_number(
    http_mock: respx.MockRouter, name: str, field: str, number: Any
) -> None:
    with pytest.raises(ValueError, match="not a number of GitHub"):
        await _ask(name, **{field: number})
    assert not http_mock.calls


@pytest.mark.parametrize("commit", ["", "main", "A" * 40, "a" * 40 + "\n"])
async def test_only_a_commit_is_reviewed(
    http_mock: respx.MockRouter, commit: str
) -> None:
    with pytest.raises(ValueError, match="hash of a commit"):
        await _ask("create_review", review=Review(commit, "x", ()))
    with pytest.raises(ValueError, match="hash of a commit"):
        await _ask("create_check", commit_sha=commit)
    assert not http_mock.calls


@pytest.mark.parametrize("body", ["", "x" * 65_536])
async def test_a_text_github_would_refuse_is_not_sent(
    http_mock: respx.MockRouter, body: str
) -> None:
    on_line = InlineComment("a.py", 1, None, body)
    for name, changes in (
        ("create_review", {"review": Review(HEAD, body, ())}),
        ("create_review", {"review": Review(HEAD, "x", (on_line,))}),
        ("put_summary", {"body": body}),
        ("create_check", {"result": CheckResult(Conclusion.SUCCESS, "x", body)}),
    ):
        with pytest.raises(ValueError, match="empty or too long"):
            await _ask(name, **changes)
    assert not http_mock.calls


# --- The review -----------------------------------------------------------------------


async def test_a_review_is_one_request_that_only_comments(
    http_mock: respx.MockRouter,
) -> None:
    route = http_mock.post(REVIEWS).respond(200, json={"id": 1})

    await _ask("create_review")

    assert _sent(route) == {
        "commit_id": HEAD,
        "event": "COMMENT",
        "body": f"body {MARK}",
        "comments": [
            {
                "path": "src/a.py",
                "start_line": 4,
                "start_side": "RIGHT",
                "line": 7,
                "side": "RIGHT",
                "body": f"one {MARK}",
            },
            {"path": "src/b.py", "line": 2, "side": "RIGHT", "body": f"two {MARK}"},
        ],
    }


async def test_a_review_that_github_took_needs_no_readable_answer(
    http_mock: respx.MockRouter,
) -> None:
    http_mock.post(REVIEWS).respond(200, content=b"<html>")

    await _ask("create_review")


# --- The summary ----------------------------------------------------------------------


async def test_the_first_summary_is_a_new_comment(http_mock: respx.MockRouter) -> None:
    http_mock.get(COMMENTS).respond(200, json=[])
    route = http_mock.post(COMMENTS).respond(201, json=_comment(77))

    assert await _ask("put_summary") == OwnSummary(77, BOT)
    assert _sent(route) == {"body": SUMMARY}


async def test_the_next_summary_replaces_our_own(http_mock: respx.MockRouter) -> None:
    http_mock.get(COMMENTS).respond(200, json=[_comment(5, body="x"), _comment(77)])
    route = http_mock.patch(f"{ROOT}/issues/comments/77").respond(200, json={})

    assert await _ask("put_summary") == OwnSummary(77, BOT)
    assert _sent(route) == {"body": SUMMARY}


@pytest.mark.parametrize(
    "changes",
    [
        {"performed_via_github_app": None},
        {"performed_via_github_app": {"id": APP + 1}},
        # Somebody who writes through our App.
        {"user": {"id": 5, "type": "User"}},
        {"user": None},
        # Another comment of ours.
        {"body": f"text\n{SUMMARY}"},
        {"body": None},
    ],
    ids=str,
)
async def test_a_copy_of_our_text_is_not_ours(
    http_mock: respx.MockRouter, changes: dict[str, Any]
) -> None:
    http_mock.get(COMMENTS).respond(200, json=[_comment(5, **changes)])
    made = http_mock.post(COMMENTS).respond(201, json=_comment(77))

    assert await _ask("find_summary") is None
    assert await _ask("put_summary") == OwnSummary(77, BOT)
    assert made.call_count == 1


async def test_the_summary_is_looked_for_on_all_pages(
    http_mock: respx.MockRouter,
) -> None:
    others = [_comment(n, body="x") for n in range(1, 51)]
    first = http_mock.get(COMMENTS, params={"per_page": 50, "page": 1}).respond(
        200, json=others
    )
    http_mock.get(COMMENTS, params={"per_page": 50, "page": 2}).respond(
        200, json=[_comment(77)]
    )

    assert await _ask("find_summary") == OwnSummary(77, BOT)
    assert first.call_count == 1


async def test_too_many_comments_are_no_reason_for_a_second_summary(
    http_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reviews, "MAX_PAGES", 2)
    others = [_comment(n, body="x") for n in range(1, 51)]
    route = http_mock.get(COMMENTS).respond(200, json=others)

    with pytest.raises(ListingTooLargeError):
        await _ask("put_summary")

    assert route.call_count == 2


async def test_a_summary_that_would_not_be_found_again_is_refused(
    http_mock: respx.MockRouter,
) -> None:
    with pytest.raises(ValueError, match="not a summary"):
        await _ask("put_summary", body="hello")
    assert not http_mock.calls


# --- What was shown before ------------------------------------------------------------


async def test_our_own_comments_say_what_was_shown(http_mock: respx.MockRouter) -> None:
    other = {"id": 5, "type": "User"}
    route = http_mock.get(ON_LINES).respond(
        200,
        json=[
            _on_line(PRINT_A),
            _on_line(PRINT_B, user=other),
            _on_line(PRINT_B, user=None),
            _on_line(PRINT_B, body="text"),
            _on_line(PRINT_B, body=None),
        ],
    )

    shown = await _ask("shown_fingerprints")

    assert shown == AlreadyShown(frozenset({PRINT_A}), complete=True)
    (call,) = route.calls
    assert dict(call.request.url.params) == {
        "sort": "created",
        "direction": "desc",
        "per_page": "50",
        "page": "1",
    }


async def test_it_says_when_not_all_comments_were_read(
    http_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reviews, "MAX_PAGES", 2)
    route = http_mock.get(ON_LINES).mock(
        side_effect=[
            httpx.Response(200, json=[_on_line(PRINT_A)] * 50),
            httpx.Response(200, json=[_on_line(PRINT_B)] * 50),
        ]
    )

    shown = await _ask("shown_fingerprints")

    assert shown == AlreadyShown(frozenset({PRINT_A, PRINT_B}), complete=False)
    assert [call.request.url.params["page"] for call in route.calls] == ["1", "2"]


# --- The check ------------------------------------------------------------------------


async def test_a_check_begins_without_a_result(http_mock: respx.MockRouter) -> None:
    route = http_mock.post(CHECKS).respond(201, json=_check())

    assert await _ask("create_check", result=None) == OwnCheck(5, APP)
    assert _sent(route) == {
        "name": "CodeSage",
        "head_sha": HEAD,
        "status": "in_progress",
    }


async def test_a_check_ends_with_its_result(http_mock: respx.MockRouter) -> None:
    made = http_mock.post(CHECKS).respond(201, json=_check())
    changed = http_mock.patch(f"{CHECKS}/5").respond(200, json=_check())

    await _ask("create_check")
    await _ask("update_check")

    state = {
        "status": "completed",
        "conclusion": "neutral",
        "output": {"title": "1 finding", "summary": f"summary {MARK}"},
    }
    assert _sent(made) == {"name": "CodeSage", "head_sha": HEAD, **state}
    assert _sent(changed) == state


# --- When it goes wrong ---------------------------------------------------------------


def _tells_nothing(error: GitHubAppError, logs: object = "") -> None:
    """No link to the library's exception, which holds the request, and none of
    what we sent or got."""
    assert error.__cause__ is None
    assert error.__context__ is None
    # Lines of this test file are in the traceback, so only of the error.
    shown = "".join(traceback.format_exception_only(error)) + repr(error) + repr(logs)
    for secret in (DUMMY_TOKEN, MARK, "a.py", API, HEAD):
        assert secret not in shown


#: name, method and address of its request, and what comes before it.
_WRITES: dict[str, tuple[str, str]] = {
    "create_review": ("POST", REVIEWS),
    "put_summary": ("POST", COMMENTS),
    "create_check": ("POST", CHECKS),
    "update_check": ("PATCH", f"{CHECKS}/5"),
}
_READS = {"find_summary": COMMENTS, "shown_fingerprints": ON_LINES}

_LIMITED = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "4102444800"}
_ELSEWHERE = {"location": "https://elsewhere.test/"}

_CERTAIN: list[Any] = [
    (httpx.Response(401), GitHubAppAuthenticationError),
    (httpx.Response(403), InstallationAccessDeniedError),
    (httpx.Response(404), InstallationAccessDeniedError),
    (httpx.Response(409), InstallationAccessDeniedError),
    (httpx.Response(422), InstallationAccessDeniedError),
    (httpx.Response(403, headers=_LIMITED), GitHubUnavailableError),
    (httpx.Response(403, headers={"retry-after": "7"}), GitHubUnavailableError),
    (httpx.Response(429), GitHubUnavailableError),
]
_UNKNOWN: list[Any] = [
    (httpx.Response(408), "HTTP 408"),
    (httpx.Response(500), "HTTP 500"),
    (httpx.Response(502), "HTTP 502"),
    (httpx.Response(202), "unexpected answer"),
    (httpx.Response(301, headers=_ELSEWHERE), "unexpected answer"),
    (httpx.Response(307, headers=_ELSEWHERE), "unexpected answer"),
    (httpx.ReadTimeout(MARK), "timeout"),
    (httpx.ConnectError(MARK), "network error"),
    (httpx.RemoteProtocolError(MARK), "network error"),
]


def _name_of_case(value: object) -> str:
    return str(getattr(value, "status_code", value))


def _with_text(answer: Any) -> Any:
    """Otherwise the same answer would be used, and read, by several tests."""
    if isinstance(answer, httpx.Response):
        return httpx.Response(
            answer.status_code, headers=answer.headers, json={"message": MARK}
        )
    return answer


@pytest.mark.parametrize("name", _WRITES)
@pytest.mark.parametrize(("answer", "error"), _CERTAIN, ids=_name_of_case)
async def test_a_clear_no_means_that_nothing_was_published(
    http_mock: respx.MockRouter, name: str, answer: Any, error: type[GitHubAppError]
) -> None:
    http_mock.get(COMMENTS).respond(200, json=[])
    method, url = _WRITES[name]
    # With a list the router would fail on a second request.
    route = http_mock.request(method, url).mock(side_effect=[_with_text(answer)])

    with capture_logs() as logs, pytest.raises(GitHubAppError) as caught:
        await _ask(name)

    assert type(caught.value) is error
    if isinstance(caught.value, InstallationAccessDeniedError):
        assert caught.value.installation_id == 42
        assert caught.value.status_code == answer.status_code
    assert route.call_count == 1
    _tells_nothing(caught.value, logs)


@pytest.mark.parametrize("name", _WRITES)
@pytest.mark.parametrize(("answer", "reason"), _UNKNOWN, ids=_name_of_case)
async def test_everything_else_may_have_been_published(
    http_mock: respx.MockRouter, name: str, answer: Any, reason: str
) -> None:
    http_mock.get(COMMENTS).respond(200, json=[])
    method, url = _WRITES[name]
    route = http_mock.request(method, url).mock(side_effect=[_with_text(answer)])

    with capture_logs() as logs, pytest.raises(PublishUnknownError) as caught:
        await _ask(name)

    assert caught.value.reason == reason
    # Whoever tries again after "unavailable" must not do so here.
    assert not isinstance(caught.value, GitHubUnavailableError)
    assert route.call_count == 1
    _tells_nothing(caught.value, logs)


@pytest.mark.parametrize("name", _READS)
@pytest.mark.parametrize(("answer", "reason"), _UNKNOWN, ids=_name_of_case)
async def test_reading_publishes_nothing_so_it_is_only_unavailable(
    http_mock: respx.MockRouter, name: str, answer: Any, reason: str
) -> None:
    route = http_mock.get(_READS[name]).mock(side_effect=[_with_text(answer)])

    with capture_logs() as logs, pytest.raises(GitHubUnavailableError) as caught:
        await _ask(name)

    assert caught.value.reason == reason
    assert route.call_count == 1
    _tells_nothing(caught.value, logs)


async def test_if_the_search_fails_no_summary_is_written(
    http_mock: respx.MockRouter,
) -> None:
    http_mock.get(COMMENTS).respond(500)

    with pytest.raises(GitHubUnavailableError):
        await _ask("put_summary")

    assert len(http_mock.calls) == 1


@pytest.mark.parametrize(
    ("headers", "seconds"),
    [
        ({"retry-after": "7"}, 7),
        ({"retry-after": "9" * 11}, None),
        ({"retry-after": MARK}, None),
        ({"x-ratelimit-reset": "1000"}, 0),
        ({}, None),
    ],
)
async def test_how_long_to_wait_is_only_taken_from_a_usable_number(
    http_mock: respx.MockRouter, headers: dict[str, str], seconds: int | None
) -> None:
    http_mock.post(REVIEWS).respond(429, headers=headers)

    with pytest.raises(GitHubUnavailableError, match="rate limited") as caught:
        await _ask("create_review")

    assert caught.value.retry_after_seconds == seconds


_BAD_ANSWERS: list[bytes] = [
    b"",
    b"<html>",
    b"\xff",
    b"[" * 200_000,
    b"null",
    b"{}",
    b'{"id": "5", "app": {"id": 1}, "user": null}',
    b'{"id": 5, "app": null, "user": {"id": 0, "type": "Bot"}}',
    b'{"id": 5, "user": null}',
]


@pytest.mark.parametrize("answer", _BAD_ANSWERS, ids=lambda answer: str(answer)[:40])
@pytest.mark.parametrize("name", ["put_summary", "create_check"])
async def test_what_was_made_but_has_no_number_is_unknown(
    http_mock: respx.MockRouter, name: str, answer: bytes
) -> None:
    http_mock.get(COMMENTS).respond(200, json=[])
    http_mock.post(_WRITES[name][1]).respond(201, content=answer)

    with pytest.raises(PublishUnknownError, match="unexpected answer") as caught:
        await _ask(name)

    _tells_nothing(caught.value)


@pytest.mark.parametrize("name", _READS)
@pytest.mark.parametrize(
    "answer",
    [
        *_BAD_ANSWERS,
        json.dumps([_comment(0)]).encode(),
        json.dumps([_comment(2**63)]).encode(),
        json.dumps([_comment(True)]).encode(),
        json.dumps([_comment(body=5)]).encode(),
        # More than was asked for.
        json.dumps([_comment()] * 51).encode(),
    ],
    ids=lambda answer: str(answer)[:40],
)
async def test_a_list_of_another_shape_is_an_error_of_ours(
    http_mock: respx.MockRouter, name: str, answer: bytes
) -> None:
    http_mock.get(_READS[name]).respond(200, content=answer)

    with pytest.raises(GitHubUnavailableError, match="unexpected answer") as caught:
        await _ask(name)

    _tells_nothing(caught.value)


@pytest.mark.parametrize(
    ("status", "packed"), [(201, True), (302, False), (422, True), (500, False)]
)
async def test_nothing_is_read_of_an_answer_that_is_not_wanted(
    http_mock: respx.MockRouter, status: int, packed: bool
) -> None:
    body = Body(gzip.compress(b"x" * 1_000_000) if packed else b"x" * 1000, 10**9)
    headers = {"content-encoding": "gzip"} if packed else {}
    http_mock.post(CHECKS).mock(
        return_value=httpx.Response(status, headers=headers, stream=body)
    )

    with pytest.raises(GitHubAppError) as caught:
        await _ask("create_check")

    assert (body.sent, body.closed) == (0, True)
    _tells_nothing(caught.value)


async def test_an_answer_without_end_is_not_read_to_its_end(
    http_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reviews, "MAX_ANSWER_BYTES", 1000)
    body = Body(b"x" * 400, 10**9)
    http_mock.post(CHECKS).mock(return_value=httpx.Response(201, stream=body))

    with pytest.raises(PublishUnknownError, match="too large") as caught:
        await _ask("create_check")

    assert (body.sent, body.closed) == (3, True)
    _tells_nothing(caught.value)


async def test_a_connection_that_breaks_while_reading_is_unknown(
    http_mock: respx.MockRouter,
) -> None:
    body = Body(b"{", 1, RuntimeError(MARK))
    http_mock.post(CHECKS).mock(return_value=httpx.Response(201, stream=body))

    with pytest.raises(PublishUnknownError, match="network error") as caught:
        await _ask("create_check")

    assert body.closed
    _tells_nothing(caught.value)


async def test_an_answer_that_never_comes_is_given_up(
    http_mock: respx.MockRouter,
) -> None:
    http_mock.post(CHECKS).mock(
        return_value=httpx.Response(201, stream=Body(b"", 1, TimeoutError(MARK)))
    )

    with pytest.raises(PublishUnknownError, match="timeout") as caught:
        await _ask("create_check")

    _tells_nothing(caught.value)


@pytest.mark.parametrize("name", METHODS)
async def test_without_permission_nothing_is_sent(
    http_mock: respx.MockRouter, name: str
) -> None:
    async def no() -> bool:
        return False

    with pytest.raises(PermissionEndedError):
        await _ask(name, still_allowed=no)
    assert not http_mock.calls


async def test_permission_is_asked_again_before_the_summary_is_written(
    http_mock: respx.MockRouter,
) -> None:
    http_mock.get(COMMENTS).respond(200, json=[_comment(77)])
    answers = [True, False]

    async def still_allowed() -> bool:
        return answers.pop(0)

    with pytest.raises(PermissionEndedError):
        await _ask("put_summary", still_allowed=still_allowed)

    assert answers == []
    assert len(http_mock.calls) == 1


# --- GitHub's limits ------------------------------------------------------------------


class Memory:
    """What ``RateLimits`` uses of Redis. The time stands still."""

    def __init__(self, seconds: int | None = None) -> None:
        self.seconds = seconds

    async def ttl(self, key: str) -> int:
        return -2 if self.seconds is None else self.seconds

    async def set(self, key: str, value: str, *, ex: int, nx: bool) -> bool:
        self.seconds = ex
        return True


def _client(memory: Any) -> GitHubReviews:
    return GitHubReviews(limits=RateLimits(memory))


async def _write(client: GitHubReviews) -> None:
    await client.create_review(
        _token(review_scope(REPOSITORY)), **WHERE, review=REVIEW, still_allowed=_yes
    )


async def _read(client: GitHubReviews) -> AlreadyShown:
    return await client.shown_fingerprints(
        _token(review_scope(REPOSITORY)), **WHERE, bot_user_id=BOT, still_allowed=_yes
    )


async def test_a_limit_met_while_publishing_is_kept_for_everybody(
    http_mock: respx.MockRouter,
) -> None:
    route = http_mock.post(REVIEWS).respond(429, headers={"retry-after": "60"})
    memory = Memory()
    for client in (_client(memory), _client(memory)):
        with pytest.raises(GitHubAppError):
            await _write(client)
    assert memory.seconds == 60
    assert route.call_count == 1


async def test_reading_waits_for_a_short_limit_and_writing_never_does(
    http_mock: respx.MockRouter,
) -> None:
    write = http_mock.post(REVIEWS).respond(200, json={"id": 1})
    read = http_mock.get(url__startswith=ON_LINES).respond(200, json=[])
    client = _client(Memory(1))
    with pytest.raises(GitHubUnavailableError, match="rate limited"):
        await _write(client)
    assert not write.called
    assert await _read(client) == AlreadyShown(frozenset(), complete=True)
    assert read.call_count == 1
