"""Encrypts the GitHub tokens of signed-in users before they are stored.

Fernet (from the ``cryptography`` package) is "authenticated encryption":
AES in CBC mode for secrecy plus an HMAC over the result, so a stored value
that was changed, cut or made up is refused instead of being decrypted to
nonsense. The key never enters the database; it comes from the settings.

Bound to its place
------------------
What is encrypted is not the bare token but a small envelope:

    {"u": <user id>, "p": "access" | "refresh", "v": "<the token>"}

Decrypting checks that the envelope names the user and the purpose it is
being read for. Somebody who can write to the database, but does not have
the key, can therefore not move one user's stored token into another
user's row and have CodeSage act with it.

Key rotation
------------
Several keys may be configured. The FIRST encrypts; ALL are tried for
decrypting. To change the key: put a new key in front, re-encrypt every row
(``uv run poe rotate-encryption-keys``), then remove the old key.

Nothing here logs, and no error carries a token, a key or a stored value.
"""

import json
from collections.abc import Sequence
from enum import StrEnum

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


def generate_key() -> str:
    """A new key: 32 bytes from the operating system's random source, as
    URL-safe base64 (44 characters)."""
    return Fernet.generate_key().decode("ascii")


class TokenPurpose(StrEnum):
    ACCESS = "access"
    REFRESH = "refresh"


class UnreadableTokenError(Exception):
    """A stored value could not be decrypted, or belongs somewhere else.

    Raised for a wrong or removed key, a damaged value and a value that was
    stored for another user or purpose alike: the caller's answer is the
    same in each case (the user has to sign in again).
    """

    def __init__(self) -> None:
        super().__init__("A stored token could not be read.")


class TokenCipher:
    def __init__(self, keys: Sequence[str]) -> None:
        if not keys:
            raise ValueError("at least one encryption key is required")
        fernets = [Fernet(key) for key in keys]
        # The first key writes. Every key reads.
        self._primary = fernets[0]
        self._all = MultiFernet(fernets)

    def __repr__(self) -> str:
        return "TokenCipher([hidden])"

    def encrypt(self, token: str, *, user_id: int, purpose: TokenPurpose) -> str:
        envelope = json.dumps(
            {"u": user_id, "p": purpose.value, "v": token}, separators=(",", ":")
        )
        # A Fernet value is URL-safe base64, so it is stored as plain text.
        return self._primary.encrypt(envelope.encode("utf-8")).decode("ascii")

    def decrypt(self, stored: str, *, user_id: int, purpose: TokenPurpose) -> str:
        """The token, if any configured key opens ``stored`` for this place."""
        token = _open(self._all, stored, user_id, purpose)
        if token is None:
            # Raised outside every `except`: no library error, and with it
            # no fragment of the value, travels along.
            raise UnreadableTokenError
        return token

    def is_current(self, stored: str, *, user_id: int, purpose: TokenPurpose) -> bool:
        """True if the FIRST key alone opens ``stored`` (nothing to rotate)."""
        return _open(self._primary, stored, user_id, purpose) is not None

    def reencrypt(self, stored: str, *, user_id: int, purpose: TokenPurpose) -> str:
        """The same token, encrypted again with the first key."""
        token = self.decrypt(stored, user_id=user_id, purpose=purpose)
        return self.encrypt(token, user_id=user_id, purpose=purpose)


def _open(
    fernet: Fernet | MultiFernet, stored: str, user_id: int, purpose: TokenPurpose
) -> str | None:
    try:
        envelope = json.loads(fernet.decrypt(stored.encode("ascii")))
    except (InvalidToken, ValueError, TypeError):
        # Wrong key, damaged value, not ASCII, not JSON.
        return None
    if not isinstance(envelope, dict):
        return None
    token = envelope.get("v")
    in_place = (
        # `type(...) is int`: True is an int in Python and must not pass as 1.
        type(envelope.get("u")) is int
        and envelope["u"] == user_id
        and envelope.get("p") == purpose.value
    )
    if not in_place or not isinstance(token, str) or not token:
        return None
    return token
