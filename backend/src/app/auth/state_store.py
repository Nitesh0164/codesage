"""The one-time ``state`` of a GitHub sign-in, kept in Redis.

A sign-in is two requests with a visit to GitHub in between. The ``state``
ties them together:

    login:     make a random state -> remember it here -> send it to GitHub
    callback:  GitHub sends it back -> look it up here -> delete it

What is stored, and why:

- The KEY is the SHA-256 of the state, not the state. Somebody who can read
  Redis cannot turn a key back into a state that a callback would accept.
- ``next``: where the browser goes after sign-in (already validated).
- ``code_verifier``: the PKCE secret (see ``app.auth.pkce``).
- ``nonce_sha256``: the hash of a second random value that lives in a
  cookie of the browser that started the sign-in. It answers "is this the
  same browser?". Without it an attacker could start a sign-in with their
  own GitHub account and send the victim the finished callback link: the
  victim would be signed in as the attacker ("login CSRF").

Two rules, both enforced by Redis itself:

- **It expires.** ``SET ... EX``: Redis deletes the entry after ten minutes.
- **It works once.** ``GETDEL`` reads and deletes in ONE step. Of two
  callbacks with the same state, only one gets the entry; the other gets
  nothing. The entry is gone before anything else is checked, so a state
  that was seen with the wrong cookie is used up as well.
"""

import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from redis.asyncio import Redis

from app.auth.pkce import new_code_verifier
from app.core.redis_client import redis_result

# `v1` is the version of the entry layout below.
KEY_PREFIX = "codesage:auth:oauth_state:v1"

# How long a visitor has to finish the sign-in at GitHub.
STATE_TTL = timedelta(minutes=10)

# secrets.token_urlsafe(32): 32 random bytes as 43 characters.
_RANDOM_VALUE = re.compile(r"[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class IssuedState:
    """What the login route needs. ``repr`` shows none of the values."""

    state: str
    browser_nonce: str
    code_verifier: str

    def __repr__(self) -> str:
        return "IssuedState([hidden])"


@dataclass(frozen=True)
class PendingLogin:
    """What a valid callback gets back."""

    next_path: str
    code_verifier: str

    def __repr__(self) -> str:
        return "PendingLogin([hidden])"


def state_key(state: str) -> str:
    return f"{KEY_PREFIX}:{_sha256(state)}"


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class OAuthStateStore:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def issue(self, next_path: str) -> IssuedState:
        """Create and remember the three random values of one sign-in."""
        issued = IssuedState(
            state=secrets.token_urlsafe(32),
            browser_nonce=secrets.token_urlsafe(32),
            code_verifier=new_code_verifier(),
        )
        entry = json.dumps(
            {
                "next": next_path,
                "code_verifier": issued.code_verifier,
                "nonce_sha256": _sha256(issued.browser_nonce),
            }
        )
        await redis_result(
            self._redis.set(
                state_key(issued.state),
                entry,
                ex=int(STATE_TTL.total_seconds()),
                # Never overwrite. With 256 random bits a clash cannot
                # happen; if it ever did, the first sign-in keeps its entry.
                nx=True,
            )
        )
        return issued

    async def consume(
        self, state: str | None, browser_nonce: str | None
    ) -> PendingLogin | None:
        """Use up a state. ``None`` unless everything fits.

        ``None`` covers every reason alike: unknown, expired, used before,
        malformed, or a browser that did not start this sign-in.
        """
        if state is None or not _RANDOM_VALUE.fullmatch(state):
            # Not something this store issued: no Redis call at all.
            return None
        raw = await redis_result(self._redis.getdel(state_key(state)))
        if raw is None:
            return None
        entry = _decode(raw)
        if entry is None:
            return None
        if browser_nonce is None or not _RANDOM_VALUE.fullmatch(browser_nonce):
            return None
        # Constant time: the comparison must not reveal how many leading
        # characters of a guess were right.
        if not hmac.compare_digest(_sha256(browser_nonce), entry["nonce_sha256"]):
            return None
        return PendingLogin(
            next_path=entry["next"], code_verifier=entry["code_verifier"]
        )


def _decode(raw: Any) -> dict[str, str] | None:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        entry = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(entry, dict):
        return None
    wanted = ("next", "code_verifier", "nonce_sha256")
    if not all(isinstance(entry.get(name), str) for name in wanted):
        return None
    return {name: entry[name] for name in wanted}
