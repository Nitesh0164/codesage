"""Installation tokens in Redis.

Asking GitHub for a token is a network round trip, and a token is valid for
an hour, so it is reused until shortly before it expires.

Key layout
----------
    codesage:github:installation_token:v1:<installation id>:<scope fingerprint>

One entry per (installation, scope). The scope fingerprint is part of the
key, so tokens with different repository or permission scopes can never
share an entry. As a second barrier the entry also stores its installation
id and scope, and ``get`` compares them with what was asked for: if they do
not match exactly, the entry is deleted and treated as a miss.

Time to live
------------
Redis removes the entry by itself ``REFRESH_MARGIN`` before the token
expires. A token is therefore never handed out with less than that margin
left, which a job needs to finish its GitHub calls.

Invalidation and its race
-------------------------
``delete_installation`` drops every entry of an installation when its tokens
are known to be outdated (uninstalled, suspended, permissions or
repositories changed). One race could undo that:

    caller  : asks GitHub for a token             (the request is on its way)
    GitHub  : access changes, webhook arrives
    worker  : delete_installation(...)            (nothing cached yet)
    caller  : stores the token it was given       <- outdated, cached anyway

So every installation has a counter, its *epoch*:

    codesage:github:installation_token_epoch:v1:<installation id>

Dropping the entries first adds one to it. A caller reads the epoch BEFORE
it asks GitHub and hands it to ``set``, which stores the token only if the
epoch is still the same. Compare and store happen in one small Lua script,
which Redis runs as a single step, so nothing can slip in between.

Tokens are stored as plain JSON. Redis is password-protected and reachable
from the backend network only, and a token is worthless after an hour.
"""

import inspect
import json
from datetime import datetime, timedelta
from typing import Any

import structlog
from pydantic import SecretStr
from redis.asyncio import Redis

from app.github.tokens import InstallationToken, TokenScope

log = structlog.get_logger(__name__)

KEY_PREFIX = "codesage:github:installation_token:v1"
EPOCH_PREFIX = "codesage:github:installation_token_epoch:v1"

# Stop using a token this long before GitHub would reject it.
REFRESH_MARGIN = timedelta(minutes=5)
# The counter only has to outlive a request to GitHub that was under way
# when it changed. Two hours is longer than any token lives.
EPOCH_TTL = timedelta(hours=2)

# KEYS[1] = epoch key, KEYS[2] = cache key
# ARGV[1] = the epoch the caller saw, ARGV[2] = value, ARGV[3] = seconds
# A missing counter counts as "0".
_SET_IF_EPOCH_UNCHANGED = """
local current = redis.call('GET', KEYS[1]) or '0'
if current ~= ARGV[1] then
  return 0
end
redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
return 1
"""


def cache_key(installation_id: int, scope: TokenScope) -> str:
    return f"{KEY_PREFIX}:{installation_id}:{scope.fingerprint()}"


def epoch_key(installation_id: int) -> str:
    return f"{EPOCH_PREFIX}:{installation_id}"


async def _result(value: Any) -> Any:
    # redis-py shares one method signature between its sync and async
    # clients, so the type checker sees "a value or something awaitable".
    if inspect.isawaitable(value):
        return await value
    return value


class InstallationTokenCache:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def get(
        self, installation_id: int, scope: TokenScope, now: datetime
    ) -> InstallationToken | None:
        """Return a cached token that is still safely usable, or ``None``."""
        key = cache_key(installation_id, scope)
        raw = await _result(self._redis.get(key))
        if raw is None:
            return None

        token = self._decode(raw)
        if (
            token is None
            or token.installation_id != installation_id
            or token.scope != scope
        ):
            # Unreadable, or not the entry that was asked for. Never use it.
            log.warning("installation_token_cache_entry_discarded", **_ids(key))
            await _result(self._redis.delete(key))
            return None
        if token.remaining(now) <= REFRESH_MARGIN:
            return None
        return token

    async def epoch(self, installation_id: int) -> int:
        """The installation's invalidation counter. Read it BEFORE asking
        GitHub for a token, and pass it to ``set``."""
        raw = await _result(self._redis.get(epoch_key(installation_id)))
        if isinstance(raw, bytes):
            raw = raw.decode("ascii", "replace")
        try:
            return int(raw) if raw is not None else 0
        except ValueError:
            # Unreadable: a value no caller can match, so nothing is cached
            # until the counter is written again.
            return -1

    async def set(self, token: InstallationToken, now: datetime, epoch: int) -> bool:
        """Store a token until ``REFRESH_MARGIN`` before it expires.

        ``epoch`` is what ``epoch()`` returned before the token was
        requested. Returns False (and stores nothing) if the installation's
        tokens were invalidated since then, or if the token is too close to
        its expiry to be worth keeping.
        """
        ttl_seconds = int((token.remaining(now) - REFRESH_MARGIN).total_seconds())
        if ttl_seconds <= 0:
            return False
        value = json.dumps(
            {
                "installation_id": token.installation_id,
                "scope": token.scope.to_dict(),
                "token": token.token.get_secret_value(),
                "expires_at": token.expires_at.isoformat(),
            }
        )
        # EX: Redis deletes the entry itself after ttl_seconds.
        key = cache_key(token.installation_id, token.scope)
        stored = await _result(
            self._redis.eval(
                _SET_IF_EPOCH_UNCHANGED,
                2,
                epoch_key(token.installation_id),
                key,
                str(epoch),
                value,
                str(ttl_seconds),
            )
        )
        if not stored:
            log.info(
                "installation_token_not_cached",
                installation_id=token.installation_id,
                reason="invalidated_meanwhile",
            )
        return bool(stored)

    async def delete_installation(self, installation_id: int) -> int:
        """Delete every cached token of one installation, whatever its scope.

        Used when the tokens are known to be dead: the App was uninstalled
        or suspended, or GitHub answered 401 to a cached token.

        The epoch moves first: a token requested before this moment can no
        longer be stored, and one stored just before is found by the scan.
        """
        counter = epoch_key(installation_id)
        await _result(self._redis.incr(counter))
        await _result(self._redis.expire(counter, int(EPOCH_TTL.total_seconds())))
        deleted = 0
        # SCAN walks the key space in small steps and never blocks Redis the
        # way KEYS would. The trailing ":" keeps installation 12 from
        # matching installation 123.
        async for key in self._redis.scan_iter(
            match=f"{KEY_PREFIX}:{installation_id}:*", count=100
        ):
            deleted += int(await _result(self._redis.delete(key)))
        return deleted

    @staticmethod
    def _decode(raw: Any) -> InstallationToken | None:
        try:
            data = json.loads(raw)
            scope = TokenScope.of(
                data["scope"]["repository_ids"], data["scope"]["permissions"]
            )
            expires_at = datetime.fromisoformat(data["expires_at"])
            installation_id = data["installation_id"]
            secret = data["token"]
            if (
                type(installation_id) is not int
                or not isinstance(secret, str)
                or not secret
                or expires_at.tzinfo is None
            ):
                return None
            return InstallationToken(
                installation_id=installation_id,
                scope=scope,
                token=SecretStr(secret),
                expires_at=expires_at,
            )
        except (ValueError, TypeError, KeyError, AttributeError):
            return None


def _ids(key: str) -> dict[str, str]:
    """The non-secret parts of a cache key, for a log line."""
    installation_id, _, fingerprint = key.removeprefix(f"{KEY_PREFIX}:").partition(":")
    return {"installation_id": installation_id, "scope_fingerprint": fingerprint[:12]}
