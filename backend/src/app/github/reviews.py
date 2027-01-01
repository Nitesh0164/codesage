"""Publishing a review, as the App: comments on lines, one summary, one check.

Two credentials, each for ONE repository and ONE permission: ``review_scope`` writes
to its pull requests, ``check_scope`` its checks. Any other token is refused before
anything is sent. The repository is named by GitHub's id, like in ``pulls``.

**What is written is never repeated here.** A second request could be a second review
in front of everybody. (Reading is, see ``rate_limit.read_again``.) What an error says
about it:

- ``PublishUnknownError``: it may be published. GitHub did not answer, or not in a
  way that says no. Look before trying again.
- every other error: it is certainly not published.

**Only what is our own is changed.** The permission would also allow to write into the
comments of other people. So there is no method that takes the number of a comment: the
summary is looked for, and it counts only if GitHub says that our App wrote it. The
text alone proves nothing, everybody can copy it. (A check can only be changed by the
App that made it; GitHub sees to that.)

``still_allowed`` is asked before every request. What GitHub sends is checked and
bounded. No error, log or repr contains a text, an address or a token.
"""

import asyncio
import contextlib
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated, Any, Literal, TypeVar

from githubkit import GitHub
from githubkit.exception import GitHubException, RequestTimeout
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app import __version__
from app.github.client import GITHUB_API_URL, REQUEST_TIMEOUT_SECONDS
from app.github.errors import (
    GitHubAppAuthenticationError,
    GitHubAppError,
    GitHubUnavailableError,
    InstallationAccessDeniedError,
    ListingTooLargeError,
    PermissionEndedError,
)
from app.github.pulls import StillAllowed
from app.github.rate_limit import (
    RateLimits,
    Refused,
    installation,
    read_again,
    refused_by,
    stop_at_errors,
)
from app.github.tokens import InstallationToken, TokenScope
from app.review.render import (
    CheckResult,
    InlineComment,
    Review,
    fingerprint_in,
    is_summary,
)

CHECK_NAME = "CodeSage"
# GitHub takes 65,536 for a comment and 65,535 for the summary of a check.
MAX_BODY_CHARS = 65_535
# A comment can have 65,536 characters, each up to four bytes: a page of 50 always
# fits into one answer, so nobody can hide the summary behind large comments.
PER_PAGE = 50
MAX_PAGES = 20
MAX_ANSWER_BYTES = 16 * 1024 * 1024
# For one whole answer, see ``pulls``.
ANSWER_TIMEOUT_SECONDS = 30.0

_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_CONFIG = ConfigDict(frozen=True, extra="ignore", hide_input_in_errors=True)
_GitHubId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


def review_scope(github_repository_id: int) -> TokenScope:
    """This repository only, and nothing but its pull requests."""
    return TokenScope.of([github_repository_id], {"pull_requests": "write"})


def check_scope(github_repository_id: int) -> TokenScope:
    """This repository only, and nothing but its checks."""
    return TokenScope.of([github_repository_id], {"checks": "write"})


class PublishUnknownError(GitHubAppError):
    """It may be published or not. Not a ``GitHubUnavailableError``: whoever tries
    again after that one must not do so here without looking first."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"GitHub may have published it ({reason}).")


@dataclass(frozen=True)
class OwnSummary:
    comment_id: int
    # The user that GitHub made for our App. Comments on lines only name this one.
    bot_user_id: int


@dataclass(frozen=True)
class OwnCheck:
    check_run_id: int
    # Ours: GitHub says so in the answer to what we made.
    app_id: int


@dataclass(frozen=True)
class AlreadyShown:
    fingerprints: frozenset[str]
    # False: there are more comments than were read. The newest are read first.
    complete: bool


# --- What GitHub sends ----------------------------------------------------------------


class _App(BaseModel):
    model_config = _CONFIG

    id: _GitHubId


class _User(BaseModel):
    model_config = _CONFIG

    id: _GitHubId
    type: str


class _Comment(BaseModel):
    model_config = _CONFIG

    id: _GitHubId
    # Null for a deleted user.
    user: _User | None
    body: str | None = None
    performed_via_github_app: _App | None = None


class _Check(BaseModel):
    model_config = _CONFIG

    id: _GitHubId
    app: _App


_COMMENT = TypeAdapter(_Comment)
_COMMENTS = TypeAdapter(Annotated[list[_Comment], Field(max_length=PER_PAGE)])
_CHECK = TypeAdapter(_Check)
_T = TypeVar("_T")


# --- The client -----------------------------------------------------------------------


class GitHubReviews:
    def __init__(
        self,
        timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
        answer_timeout_seconds: float = ANSWER_TIMEOUT_SECONDS,
        *,
        limits: RateLimits | None = None,
    ) -> None:
        self._limits = limits or RateLimits()
        self._timeout = timeout_seconds
        self._answer_timeout = answer_timeout_seconds

    async def create_review(
        self,
        token: InstallationToken,
        *,
        github_repository_id: int,
        number: int,
        review: Review,
        still_allowed: StillAllowed,
    ) -> None:
        """All comments or none. ``InstallationAccessDeniedError`` with status 422: a
        line is not in the diff any more, or the commit is not in the pull request."""
        _require_scope(token, review_scope(github_repository_id))
        _require_number(number)
        _require_sha(review.commit_sha)
        for body in (review.body, *(one.body for one in review.comments)):
            _require_body(body)
        async with self._open(token, still_allowed) as github:
            await github.write(
                "POST",
                f"/repositories/{github_repository_id}/pulls/{number}/reviews",
                {
                    "commit_id": review.commit_sha,
                    # Only comments. It neither approves nor asks for changes.
                    "event": "COMMENT",
                    "body": review.body,
                    "comments": [_on_a_line(one) for one in review.comments],
                },
                expected=200,
            )

    async def find_summary(
        self,
        token: InstallationToken,
        *,
        github_repository_id: int,
        number: int,
        app_id: int,
        still_allowed: StillAllowed,
    ) -> OwnSummary | None:
        """``ListingTooLargeError`` if there are too many comments to say no."""
        _require_scope(token, review_scope(github_repository_id))
        _require_number(number)
        _require_number(app_id)
        async with self._open(token, still_allowed) as github:
            return await _find_summary(github, github_repository_id, number, app_id)

    async def put_summary(
        self,
        token: InstallationToken,
        *,
        github_repository_id: int,
        number: int,
        app_id: int,
        body: str,
        still_allowed: StillAllowed,
    ) -> OwnSummary:
        """Writes our summary again, or for the first time."""
        _require_scope(token, review_scope(github_repository_id))
        _require_number(number)
        _require_number(app_id)
        _require_body(body)
        if not is_summary(body):
            # It would not be found the next time.
            raise ValueError("not a summary")
        comments = f"/repositories/{github_repository_id}/issues"
        async with self._open(token, still_allowed) as github:
            own = await _find_summary(github, github_repository_id, number, app_id)
            if own is not None:
                await github.write(
                    "PATCH",
                    f"{comments}/comments/{own.comment_id}",
                    {"body": body},
                    expected=200,
                )
                return own
            # A pull request is an issue to this part of GitHub's API.
            answer = await github.write(
                "POST", f"{comments}/{number}/comments", {"body": body}, expected=201
            )
        made = _after_writing(_COMMENT, answer)
        if made.user is None:
            raise PublishUnknownError("unexpected answer")
        return OwnSummary(made.id, made.user.id)

    async def shown_fingerprints(
        self,
        token: InstallationToken,
        *,
        github_repository_id: int,
        number: int,
        bot_user_id: int,
        still_allowed: StillAllowed,
    ) -> AlreadyShown:
        """What our earlier comments on lines of this pull request are about."""
        _require_scope(token, review_scope(github_repository_id))
        _require_number(number)
        _require_number(bot_user_id)
        found: set[str] = set()
        async with self._open(token, still_allowed) as github:
            for page in range(1, MAX_PAGES + 1):
                comments = await github.read(
                    f"/repositories/{github_repository_id}/pulls/{number}/comments"
                    f"?sort=created&direction=desc&per_page={PER_PAGE}&page={page}",
                    _COMMENTS,
                )
                for comment in comments:
                    # GitHub does not name the App for these, only its user.
                    if comment.user is None or comment.user.id != bot_user_id:
                        continue
                    mark = fingerprint_in(comment.body or "")
                    if mark is not None:
                        found.add(mark)
                if len(comments) < PER_PAGE:
                    return AlreadyShown(frozenset(found), complete=True)
        return AlreadyShown(frozenset(found), complete=False)

    async def create_check(
        self,
        token: InstallationToken,
        *,
        github_repository_id: int,
        commit_sha: str,
        result: CheckResult | None,
        still_allowed: StillAllowed,
    ) -> OwnCheck:
        """``result`` None: the review has only begun."""
        _require_scope(token, check_scope(github_repository_id))
        _require_sha(commit_sha)
        async with self._open(token, still_allowed) as github:
            answer = await github.write(
                "POST",
                f"/repositories/{github_repository_id}/check-runs",
                {"name": CHECK_NAME, "head_sha": commit_sha, **_state(result)},
                expected=201,
            )
        made = _after_writing(_CHECK, answer)
        return OwnCheck(made.id, made.app.id)

    async def update_check(
        self,
        token: InstallationToken,
        *,
        github_repository_id: int,
        check_run_id: int,
        result: CheckResult,
        still_allowed: StillAllowed,
    ) -> None:
        """Repeating this one is harmless, whatever the error was."""
        _require_scope(token, check_scope(github_repository_id))
        _require_number(check_run_id)
        async with self._open(token, still_allowed) as github:
            await github.write(
                "PATCH",
                f"/repositories/{github_repository_id}/check-runs/{check_run_id}",
                _state(result),
                expected=200,
            )

    @contextlib.asynccontextmanager
    async def _open(
        self, token: InstallationToken, still_allowed: StillAllowed
    ) -> AsyncIterator["_Connection"]:
        async with GitHub(
            base_url=GITHUB_API_URL,
            timeout=self._timeout,
            user_agent=f"codesage/{__version__}",
            http_cache=False,
            # A repeated request could be a second review.
            auto_retry=False,
            # The token goes to GitHub's API and nowhere a redirect points.
            follow_redirects=False,
            async_event_hooks={"response": [stop_at_errors, _only_plain_answers]},
        ) as github:
            yield _Connection(
                github, token, self._answer_timeout, still_allowed, self._limits
            )


class _Connection:
    """The requests of one operation, with its token and one open client."""

    def __init__(
        self,
        github: GitHub[Any],
        token: InstallationToken,
        answer_timeout: float,
        still_allowed: StillAllowed,
        limits: RateLimits,
    ) -> None:
        self._limits = limits
        self._github = github
        self._token = token
        self._answer_timeout = answer_timeout
        self._still_allowed = still_allowed

    async def read(self, path: str, shape: TypeAdapter[_T]) -> _T:
        async def once() -> bytes:
            answer = await self._send("GET", path, None, expected=200)
            if isinstance(answer, _Failure):
                raise answer.error or GitHubUnavailableError(answer.reason)
            return answer

        answer = await read_again(once)
        value = _parsed(shape, answer)
        if value is None:
            raise GitHubUnavailableError("unexpected answer")
        return value

    async def write(
        self,
        method: Literal["POST", "PATCH"],
        path: str,
        body: dict[str, Any],
        *,
        expected: int,
    ) -> bytes:
        answer = await self._send(method, path, body, expected=expected)
        if isinstance(answer, _Failure):
            raise answer.error or PublishUnknownError(answer.reason)
        return answer

    async def _send(
        self, method: str, path: str, body: dict[str, Any] | None, *, expected: int
    ) -> "bytes | _Failure":
        """One request. A failure is returned and raised by the caller: then it does
        not lead to the library's exception, which holds the request with its
        Authorization header and its body."""
        who = installation(self._token.installation_id)
        # Only reading waits. What is written comes now or not at all.
        await self._limits.ask_first(who, may_wait=method == "GET")
        # After the waiting: this is the answer for the moment of the request.
        if not await self._still_allowed():
            raise PermissionEndedError
        secret = self._token.token.get_secret_value()
        try:
            async with asyncio.timeout(self._answer_timeout):
                response: Any = await self._github.arequest(
                    method,
                    path,
                    json=body,
                    headers={
                        "Authorization": f"Bearer {secret}",
                        "Accept": "application/vnd.github+json",
                        # Packed, a few bytes could become gigabytes.
                        "Accept-Encoding": "identity",
                    },
                    stream=True,
                )
                try:
                    if response.status_code != expected:
                        return _Failure("unexpected answer")
                    return await _all_of(response.raw_response)
                finally:
                    await response.raw_response.aclose()
        except TimeoutError:
            return _Failure("timeout")
        except GitHubException as exc:
            refused = refused_by(exc)
            if refused is None:
                timed_out = isinstance(exc, RequestTimeout)
                return _Failure("timeout" if timed_out else "network error")
        except Exception:
            # While reading, errors come from the layer below the library, which is
            # not imported in this project.
            return _Failure("network error")
        await self._limits.remember(who, refused)
        return _failure(refused, self._token.installation_id)


async def _find_summary(
    github: _Connection, repository_id: int, number: int, app_id: int
) -> OwnSummary | None:
    for page in range(1, MAX_PAGES + 1):
        # The oldest come first, and ours is usually one of them.
        comments = await github.read(
            f"/repositories/{repository_id}/issues/{number}/comments"
            f"?per_page={PER_PAGE}&page={page}",
            _COMMENTS,
        )
        for comment in comments:
            app, user = comment.performed_via_github_app, comment.user
            if (
                app is not None
                and app.id == app_id
                # GitHub also names the App if a user writes THROUGH it.
                and user is not None
                and user.type == "Bot"
                and is_summary(comment.body or "")
            ):
                return OwnSummary(comment.id, user.id)
        if len(comments) < PER_PAGE:
            return None
    raise ListingTooLargeError


def _on_a_line(comment: InlineComment) -> dict[str, Any]:
    # RIGHT: the new version of the file.
    where: dict[str, Any] = {
        "path": comment.path,
        "line": comment.line,
        "side": "RIGHT",
        "body": comment.body,
    }
    if comment.start_line is not None:
        where |= {"start_line": comment.start_line, "start_side": "RIGHT"}
    return where


def _state(result: CheckResult | None) -> dict[str, Any]:
    if result is None:
        return {"status": "in_progress"}
    _require_body(result.summary)
    return {
        "status": "completed",
        "conclusion": result.conclusion.value,
        "output": {"title": result.title, "summary": result.summary},
    }


def _require_scope(token: InstallationToken, scope: TokenScope) -> None:
    if token.scope != scope:
        raise ValueError("the token is not limited to this")


def _require_number(number: int) -> None:
    if type(number) is not int or number <= 0:
        raise ValueError("not a number of GitHub")


def _require_sha(commit_sha: str) -> None:
    if not _SHA.fullmatch(commit_sha):
        raise ValueError("not the hash of a commit")


def _require_body(body: str) -> None:
    if not 0 < len(body) <= MAX_BODY_CHARS:
        raise ValueError("a text is empty or too long for GitHub")


# --- Answers --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Failure:
    reason: str
    # Set if it is certain that nothing has happened.
    error: GitHubAppError | None = None


async def _only_plain_answers(response: Any) -> None:
    """A hook, see ``stop_at_errors``. Packed was not asked for."""
    packed = response.headers.get("content-encoding", "identity") != "identity"
    if response.status_code >= 300 or packed:
        raise Refused(response.status_code, None)


def _failure(refused: Refused, installation_id: int) -> _Failure:
    status = refused.status
    if status < 400:
        # A redirect, or packed although nobody asked for it.
        return _Failure("unexpected answer")
    if status == 408 or status >= 500:
        # It may have happened nevertheless.
        return _Failure(f"HTTP {status}")
    reason = "refused"
    if status == 401:
        return _Failure(
            reason,
            GitHubAppAuthenticationError(
                "GitHub rejected the installation token (HTTP 401)."
            ),
        )
    if refused.limit is not None:
        # A limit: GitHub has not even looked at it.
        return _Failure(reason, refused.unavailable())
    # 403: no permission, or the conversation is locked. 404: it is gone. 422: GitHub
    # refused the content.
    return _Failure(reason, InstallationAccessDeniedError(installation_id, status))


async def _all_of(response: Any) -> "bytes | _Failure":
    content = bytearray()
    async for piece in response.aiter_bytes():
        content += piece
        if len(content) > MAX_ANSWER_BYTES:
            return _Failure("answer too large")
    return bytes(content)


def _parsed(shape: TypeAdapter[_T], answer: bytes) -> _T | None:
    # RecursionError: thousands of brackets. The validation error holds the answer,
    # so nothing is raised from in here.
    with contextlib.suppress(ValidationError, ValueError, RecursionError):
        return shape.validate_python(json.loads(answer))
    return None


def _after_writing(shape: TypeAdapter[_T], answer: bytes) -> _T:
    made = _parsed(shape, answer)
    if made is None:
        # It is there, but nobody knows under which number.
        raise PublishUnknownError("unexpected answer")
    return made
