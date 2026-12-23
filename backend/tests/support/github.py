"""Helpers for tests that talk to a mocked GitHub API."""

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt
import respx
from cryptography.hazmat.primitives.asymmetric import rsa

API = "https://api.github.com"
NOW = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
CLIENT_ID = "Iv23liTESTONLY"

# DUMMY, TEST-ONLY VALUE: stands in for an installation token. It is shaped
# unlike a real one on purpose, so no scanner mistakes it for a credential.
DUMMY_TOKEN = "dummy-installation-credential-0001"


def token_url(installation_id: int) -> str:
    return f"{API}/app/installations/{installation_id}/access_tokens"


def token_answer(
    value: str = DUMMY_TOKEN, expires_in: timedelta = timedelta(hours=1)
) -> dict[str, Any]:
    """What GitHub answers to a token request (with fields we ignore)."""
    return {
        "token": value,
        "expires_at": (NOW + expires_in).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "permissions": {"metadata": "read"},
        "repository_selection": "selected",
    }


def mock_token(
    router: respx.MockRouter,
    installation_id: int = 42,
    value: str = DUMMY_TOKEN,
    expires_in: timedelta = timedelta(hours=1),
) -> respx.Route:
    return router.post(token_url(installation_id)).mock(
        return_value=httpx.Response(201, json=token_answer(value, expires_in))
    )


def sent_jwt(request: httpx.Request) -> str:
    """The JWT a request carried in its Authorization header."""
    scheme, _, credential = request.headers["authorization"].partition(" ")
    assert scheme == "Bearer"
    return credential


def verified_claims(token: str, key: rsa.RSAPrivateKey) -> dict[str, Any]:
    """Verify a JWT's signature with the public key and return its claims."""
    claims: dict[str, Any] = jwt.decode(
        token,
        key.public_key(),
        algorithms=["RS256"],
        options={"verify_exp": False, "verify_iat": False},
    )
    return claims
