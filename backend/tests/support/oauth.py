"""Helpers for the "Sign in with GitHub" tests. GitHub is always mocked."""

from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import respx

from app.auth.pkce import new_code_verifier
from app.auth.state_store import IssuedState, PendingLogin
from app.github.oauth import GitHubUser, UserTokens
from app.services.login import NewSession

NOW = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
CLIENT_ID = "Iv23liTESTONLY"
BASE_URL = "http://127.0.0.1:5174"
CALLBACK_URL = f"{BASE_URL}/auth/github/callback"

ACCESS_TOKEN_URL = "https://github.com/login/oauth/access_token"
USER_URL = "https://api.github.com/user"

# DUMMY, TEST-ONLY VALUES - not credentials. Each is shaped unlike a real
# one and is unique, so a test can search logs and errors for it.
# pragma: allowlist nextline secret
DUMMY_CLIENT_SECRET = "dummy-test-only-client-value-0000000001"
DUMMY_CODE = "dummy-test-only-code-0002"
DUMMY_ACCESS = "dummy-test-only-user-access-0003"
DUMMY_REFRESH = "dummy-test-only-user-refresh-0004"

# The value of a session cookie: 43 characters, like a real token.
DUMMY_SESSION = "dummy-test-only-session-token-".ljust(43, "5")

# Everything that must never show up in a log line, an error or an answer.
LEAK_VALUES = (DUMMY_CLIENT_SECRET, DUMMY_CODE, DUMMY_ACCESS, DUMMY_REFRESH)

GITHUB_USER_ID = 31337
# Profile data is not secret, but it is not logged either.
LOGIN_NAME = "octo-leak-marker"


def token_answer(**overrides: Any) -> dict[str, Any]:
    """What GitHub answers to a successful code exchange."""
    answer: dict[str, Any] = {
        "access_token": DUMMY_ACCESS,
        "expires_in": 28800,
        "refresh_token": DUMMY_REFRESH,
        "refresh_token_expires_in": 15897600,
        "scope": "",
        "token_type": "bearer",
    }
    answer.update(overrides)
    return answer


def user_answer(**overrides: Any) -> dict[str, Any]:
    """The part of ``GET /user`` that matters, plus fields we ignore."""
    answer: dict[str, Any] = {
        "id": GITHUB_USER_ID,
        "login": LOGIN_NAME,
        "name": "Octo Cat",
        "avatar_url": "https://avatars.githubusercontent.com/u/31337?v=4",
        "email": "ignored@example.com",
        "site_admin": False,
    }
    answer.update(overrides)
    return answer


def mock_exchange(
    router: respx.MockRouter, answer: dict[str, Any] | None = None, status: int = 200
) -> respx.Route:
    return router.post(ACCESS_TOKEN_URL).mock(
        return_value=httpx.Response(status, json=answer or token_answer())
    )


def mock_user(
    router: respx.MockRouter, answer: dict[str, Any] | None = None, status: int = 200
) -> respx.Route:
    return router.get(USER_URL).mock(
        return_value=httpx.Response(status, json=answer or user_answer())
    )


def query_of(url: str) -> dict[str, str]:
    """The query parameters of a URL; each must appear exactly once."""
    pairs = parse_qs(urlsplit(url).query, keep_blank_values=True)
    assert all(len(values) == 1 for values in pairs.values()), pairs
    return {name: values[0] for name, values in pairs.items()}


class MemoryStateStore:
    """The state store's contract, in memory. For tests of the layers above;
    the real store is tested against the real test Redis."""

    def __init__(self) -> None:
        self.entries: dict[str, tuple[str, PendingLogin]] = {}
        self.fail = False
        self.issued: list[IssuedState] = []

    async def issue(self, next_path: str) -> IssuedState:
        if self.fail:
            raise ConnectionError("redis is down")
        number = len(self.issued)
        issued = IssuedState(
            state=f"state-{number:02d}".ljust(43, "s"),
            browser_nonce=f"nonce-{number:02d}".ljust(43, "n"),
            code_verifier=new_code_verifier(),
        )
        self.issued.append(issued)
        self.entries[issued.state] = (
            issued.browser_nonce,
            PendingLogin(next_path=next_path, code_verifier=issued.code_verifier),
        )
        return issued

    async def consume(
        self, state: str | None, browser_nonce: str | None
    ) -> PendingLogin | None:
        if self.fail:
            raise ConnectionError("redis is down")
        entry = self.entries.pop(state or "", None)
        if entry is None or entry[0] != browser_nonce:
            return None
        return entry[1]


class MemoryCompletion:
    """Stands in for ``app.services.accounts.LoginRecorder``: records what a
    confirmed sign-in hands over and answers with a fixed session."""

    def __init__(self) -> None:
        self.calls: list[tuple[GitHubUser, UserTokens, str | None]] = []
        self.fail: Exception | None = None

    async def __call__(
        self, user: GitHubUser, tokens: UserTokens, previous_session: str | None
    ) -> NewSession:
        if self.fail is not None:
            raise self.fail
        self.calls.append((user, tokens, previous_session))
        return NewSession(token=DUMMY_SESSION, max_age_seconds=3600)
