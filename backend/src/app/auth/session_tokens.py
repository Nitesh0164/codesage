"""Session tokens: the random value in the browser's session cookie.

    browser cookie   the token itself (43 characters, 256 bits of randomness)
    database         only its SHA-256 hash
    frontend code    only the CSRF token derived from it

Why a plain SHA-256 and not a slow password hash: slow hashes (bcrypt,
argon2) exist because people choose guessable passwords. This token is 32
random bytes; nobody can guess it, fast hash or not. The hash only makes
sure that a copy of the database does not contain usable sessions.

The CSRF token is ``HMAC-SHA256(key = session token, "codesage:csrf:v1")``.
It needs no storage, changes with every session, and cannot be turned back
into the session token. A page on another site can neither read it (the
browser's same-origin policy) nor compute it (the cookie is HttpOnly).
"""

import base64
import hashlib
import hmac
import re
import secrets

# 32 random bytes as URL-safe base64 without padding: always 43 characters.
_TOKEN_BYTES = 32
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")

_CSRF_LABEL = b"codesage:csrf:v1"


def new_session_token() -> str:
    return secrets.token_urlsafe(_TOKEN_BYTES)


def is_well_formed(token: str | None) -> bool:
    """Has the shape of a session or CSRF token. Says nothing about validity."""
    return token is not None and _TOKEN.fullmatch(token) is not None


def session_token_hash(token: str) -> bytes:
    """What the database stores and looks up: 32 bytes."""
    return hashlib.sha256(token.encode("ascii")).digest()


def csrf_token_for(session_token: str) -> str:
    """The CSRF token that belongs to this session, 43 characters."""
    digest = hmac.new(
        session_token.encode("ascii"), _CSRF_LABEL, hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
