"""GitHub's rate limits: how to recognise one, and not asking again too early.

**A limit is not a refusal.** Both can arrive as a 403. One says "later", the other
"no", and after a "no" stored permissions are deleted. So:

- 429 is always a limit.
- 403 is a limit if GitHub says so: with ``retry-after``, with
  ``x-ratelimit-remaining: 0``, or in the words of its message. Its secondary limits
  (too much at once) may come without any of the headers.
- Every other 403, and every 404, is a refusal. Also if the message cannot be read.

**Who was told to wait is remembered in Redis**, for all processes, and every client
asks here before a request. Going on during a limit makes it longer, and GitHub may
block an App for it. There is one entry for each credential that GitHub counts for:
an installation, the App itself, a user.

**A header never blocks for long.** GitHub's longest window is an hour. Whatever is
above that, or is no number, counts as "not said": then it is a minute, as GitHub asks.

**Without Redis everything goes on without the memory.** GitHub still answers with its
limit then, it is only asked once more than necessary.

Nothing here repeats a request that changes something. Reading may wait for a few
seconds (``ask_first``, ``read_again``), everything longer is an error that says when.

This module does not know the HTTP library: a client hangs ``stop_at_errors`` into it
and gets a ``Refused`` back (``refused_by``).
"""

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

import structlog
from pydantic import SecretStr
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.clock import utc_now
from app.core.redis_client import redis_result
from app.github.errors import GitHubUnavailableError

log = structlog.get_logger(__name__)

KEY_PREFIX = "codesage:github:rate_limited:v1"
# Callers compare with this one (``access_sync``, ``admin_check``).
RATE_LIMITED = "rate limited"

MAX_SECONDS = 3_600
# GitHub: "wait for at least one minute".
DEFAULT_SECONDS = 60
# The longest a request for reading waits instead of failing.
MAX_WAIT_SECONDS = 5
# One question to Redis, and how long it is left alone after it did not answer.
REDIS_TIMEOUT_SECONDS = 1.0
PAUSE_SECONDS = 30.0

_MAX_ERROR_BYTES = 4_096
_ERROR_TIMEOUT_SECONDS = 5.0
# How GitHub begins these two messages.
_LIMIT_MESSAGES = (
    "You have exceeded a secondary rate limit",
    "API rate limit exceeded",
)
_T = TypeVar("_T")


# --- Recognising it -------------------------------------------------------------------


@dataclass(frozen=True)
class Limit:
    # None: GitHub did not say, or nothing one could believe.
    seconds: int | None


class Refused(Exception):
    """An answer that is an error. Status and limit, nothing of its text."""

    def __init__(self, status: int, limit: Limit | None) -> None:
        super().__init__()
        self.status = status
        self.limit = limit

    def unavailable(self) -> GitHubUnavailableError | None:
        """If it says nothing about what was asked for. None: GitHub has decided."""
        if self.limit is not None:
            return GitHubUnavailableError(RATE_LIMITED, self.limit.seconds)
        if self.status >= 500:
            return GitHubUnavailableError(f"HTTP {self.status}")
        return None


async def stop_at_errors(response: Any) -> None:
    """A hook for the HTTP library, called before it reads anything of the body. It
    would read an error to its end; here the connection is closed instead."""
    status = response.status_code
    if status >= 400:
        raise Refused(status, await _limit_in(response))


def refused_by(error: BaseException) -> Refused | None:
    """The library wraps what a hook raises."""
    cause = error.__cause__
    return cause if isinstance(cause, Refused) else None


async def _limit_in(response: Any) -> Limit | None:
    status, headers = response.status_code, response.headers
    if status == 429 or (
        status == 403
        and (
            "retry-after" in headers
            or headers.get("x-ratelimit-remaining") == "0"
            or await _message_says_so(response)
        )
    ):
        return Limit(_seconds(headers))
    return None


async def _message_says_so(response: Any) -> bool:
    """Only the beginning is read. Whatever goes wrong: then it does not say so."""
    content = bytearray()
    try:
        async with asyncio.timeout(_ERROR_TIMEOUT_SECONDS):
            async for piece in response.aiter_bytes():
                content += piece
                if len(content) > _MAX_ERROR_BYTES:
                    return False
        message = json.loads(content)["message"]
        return isinstance(message, str) and message.startswith(_LIMIT_MESSAGES)
    except Exception:
        return False


def _seconds(headers: Mapping[str, str]) -> int | None:
    seconds = _number(headers.get("retry-after"))
    if seconds is None:
        reset = _number(headers.get("x-ratelimit-reset"))
        if reset is None:
            return None
        seconds = max(0, reset - int(utc_now().timestamp()))
    return seconds if seconds <= MAX_SECONDS else None


def _number(text: str | None) -> int | None:
    # Ten digits are enough for a time of today.
    if text is None or not (text.isascii() and text.isdigit() and len(text) <= 10):
        return None
    return int(text)


# --- Remembering it -------------------------------------------------------------------


# Requests with an App JWT.
APP = "app"


def installation(installation_id: int) -> str:
    return f"installation:{installation_id}"


def user(access_token: SecretStr) -> str:
    """A hash: the token itself is in no key. It is random and long, so nobody can
    find it by trying."""
    secret = access_token.get_secret_value().encode()
    return f"user:{hashlib.sha256(secret).hexdigest()}"


class RateLimits:
    def __init__(
        self, redis: Redis | None = None, *, timer: Callable[[], float] = time.monotonic
    ) -> None:
        """Without ``redis`` nothing is remembered."""
        self._redis = redis
        self._timer = timer
        self._paused_until = float("-inf")

    async def ask_first(self, who: str, *, may_wait: bool = False) -> None:
        """Returns if a request may be sent. ``may_wait``: a few seconds, for
        reading only."""
        left = await self._left(who)
        if left <= 0:
            return
        if may_wait and left <= MAX_WAIT_SECONDS:
            await asyncio.sleep(left)
            return
        raise GitHubUnavailableError(RATE_LIMITED, left)

    async def remember(self, who: str, refused: Refused | None) -> None:
        """Whatever a request came to. Only a limit is kept."""
        if refused is None or refused.limit is None:
            return
        seconds = refused.limit.seconds
        if seconds is None:
            seconds = DEFAULT_SECONDS
        # Zero would be no entry at all.
        seconds = max(seconds, 1)
        # Names a number of ours or a hash, so only the kind is logged.
        log.warning("github_rate_limited", kind=who.partition(":")[0], seconds=seconds)
        key = f"{KEY_PREFIX}:{who}"

        async def store(redis: Redis) -> None:
            # Two limits can hold at once. The longer one counts.
            if not await redis_result(redis.set(key, "1", ex=seconds, nx=True)):
                await redis_result(redis.expire(key, seconds, gt=True))

        await self._redis_or(None, store)

    async def _left(self, who: str) -> int:
        async def ask(redis: Redis) -> int:
            # Redis counts the time itself: no clock of ours is involved.
            return int(await redis_result(redis.ttl(f"{KEY_PREFIX}:{who}")))

        # Below zero: no entry, or one without an end, which is none of ours. A
        # longer time than we ever store is none of ours either.
        left = await self._redis_or(0, ask)
        return left if left <= MAX_SECONDS else 0

    async def _redis_or(
        self, otherwise: _T, question: Callable[[Redis], Awaitable[_T]]
    ) -> _T:
        if self._redis is None or self._timer() < self._paused_until:
            return otherwise
        try:
            async with asyncio.timeout(REDIS_TIMEOUT_SECONDS):
                return await question(self._redis)
        except (RedisError, OSError, TimeoutError) as error:
            # Otherwise each of the many requests of a review would wait for it.
            self._paused_until = self._timer() + PAUSE_SECONDS
            log.warning("github_limits_unknown", error_type=type(error).__name__)
            return otherwise


async def read_again(read: Callable[[], Awaitable[_T]]) -> _T:
    """``read``, and once more if GitHub only wanted a few seconds. NEVER for a request
    that changes something."""
    try:
        return await read()
    except GitHubUnavailableError as error:
        seconds = error.retry_after_seconds
        if error.reason != RATE_LIMITED or seconds is None:
            raise
        if seconds > MAX_WAIT_SECONDS:
            raise
    await asyncio.sleep(max(seconds, 1))
    return await read()
