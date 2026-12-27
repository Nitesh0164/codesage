"""PKCE: "Proof Key for Code Exchange" (RFC 7636).

The problem it solves: the authorization code travels through the browser
(in a redirect URL). Whoever gets hold of it could try to exchange it.

    1. Before the redirect, make a random secret: the *verifier*. Keep it.
    2. Send GitHub only its SHA-256 hash: the *challenge*.
    3. When exchanging the code, send the verifier itself.

GitHub hashes the verifier and compares it with the challenge it remembers.
A stolen code is useless without the verifier, and the verifier never
passed through the browser. CodeSage also sends its client secret, so this
is a second, independent lock.
"""

import base64
import hashlib
import secrets

# GitHub accepts only S256; the "plain" method is not supported.
CHALLENGE_METHOD = "S256"


def new_code_verifier() -> str:
    """32 random bytes as 43 URL-safe characters (the RFC's minimum length)."""
    return secrets.token_urlsafe(32)


def code_challenge(verifier: str) -> str:
    """base64url(SHA-256(verifier)) without padding: 43 characters."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
