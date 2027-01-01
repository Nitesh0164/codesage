"""Sign in with GitHub: the three things CodeSage says to GitHub.

GitHub calls this the *web application flow* for a GitHub App:

    1. ``build_authorize_url``  the address the browser is sent to. The
       visitor signs in at GitHub (CodeSage never sees a password) and
       GitHub sends the browser back with a one-time ``code``.
    2. ``exchange_code``        server to server: the code, the client
       secret and the PKCE verifier are swapped for a *user access token*.
    3. ``get_user``             ``GET /user`` with that token: who is this?

A user access token acts as the user, limited to what both the user and the
App may do. It is a credential like a password: it is held in ``SecretStr``,
never logged, never part of an error message, and never returned by a route.

Like ``client.py`` this module turns every failure into one of our own
errors and raises it outside the ``except`` block, so no library exception
(which holds the request, including the client secret) travels further.

A rate limit is recognised like everywhere (``rate_limit``), but not remembered, and
nothing waits or is repeated. Two of the three requests have no user yet: an entry for
them would be one for everybody, and one visitor could lock all others out. The third
has a token that was made a moment ago, so nobody was ever told to wait with it.
"""

from datetime import datetime, timedelta
from typing import Annotated, Any
from urllib.parse import urlencode

from githubkit import GitHub
from githubkit.exception import GitHubException, RequestTimeout
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from app import __version__
from app.auth.pkce import CHALLENGE_METHOD
from app.github.client import GITHUB_API_URL, REQUEST_TIMEOUT_SECONDS
from app.github.errors import (
    GitHubAppError,
    GitHubUnavailableError,
    OAuthExchangeError,
    TokenRefreshRefusedError,
    UserTokenRejectedError,
)
from app.github.rate_limit import Refused, refused_by, stop_at_errors

# Constants, not settings, on purpose: the client secret is sent to the
# second address, and a configurable address could send it somewhere else.
AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
# `noqa`: the linter reads "TOKEN" in the name and suspects a password; this
# is a public address.
ACCESS_TOKEN_URL = "https://github.com/login/oauth/access_token"  # noqa: S105

# GitHub's error names for a refused exchange that CodeSage tells apart.
# Anything else is reported as "other": free text from GitHub is not kept.
_KNOWN_EXCHANGE_ERRORS = frozenset(
    {
        "bad_verification_code",
        "incorrect_client_credentials",
        "redirect_uri_mismatch",
        "unverified_user_email",
    }
)
# These two mean "fix the settings", not "try again".
_CONFIGURATION_ERRORS = frozenset(
    {"incorrect_client_credentials", "redirect_uri_mismatch"}
)


# The one answer that means "this refresh token is wrong, used or expired".
_DEAD_REFRESH_TOKEN = "bad_refresh_token"  # noqa: S105 - an error name
_KNOWN_REFRESH_ERRORS = frozenset(
    {_DEAD_REFRESH_TOKEN, "incorrect_client_credentials", "unauthorized_client"}
)


class GitHubUser(BaseModel):
    """The few public profile fields CodeSage reads. No email address."""

    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    # The numeric id never changes; the login can be renamed.
    id: Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
    login: Annotated[str, Field(min_length=1, max_length=100)]
    name: Annotated[str, Field(max_length=255)] | None = None
    avatar_url: Annotated[str, Field(max_length=500)] | None = None


class UserTokens(BaseModel):
    """What an exchange returns. Printing it shows no token."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    access_token: SecretStr
    # None if the App is set to tokens that do not expire.
    expires_at: datetime | None = None
    refresh_token: SecretStr | None = None
    refresh_token_expires_at: datetime | None = None


class _TokenAnswer(BaseModel):
    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    access_token: Annotated[SecretStr, Field(min_length=1)]
    token_type: str
    expires_in: Annotated[int, Field(gt=0)] | None = None
    refresh_token: Annotated[SecretStr, Field(min_length=1)] | None = None
    refresh_token_expires_in: Annotated[int, Field(gt=0)] | None = None


def build_authorize_url(
    *, client_id: str, redirect_uri: str, state: str, code_challenge: str
) -> str:
    """The GitHub page a visitor is sent to.

    Nothing secret is in it: the client id is public, the state is random
    and only meaningful together with our Redis entry, and the challenge is
    a hash. No ``scope``: what a GitHub App may do is decided by its
    permissions, not by the sign-in request.
    """
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": CHALLENGE_METHOD,
        }
    )
    return f"{AUTHORIZE_URL}?{query}"


class GitHubOAuthClient:
    def __init__(
        self,
        client_id: str,
        client_secret: SecretStr,
        timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._github = GitHub(
            base_url=GITHUB_API_URL,
            timeout=timeout_seconds,
            user_agent=f"codesage/{__version__}",
            # Answers contain credentials: never written to a cache.
            http_cache=False,
            # A code works once. A retry could only fail.
            auto_retry=False,
            # A redirect that keeps the method (307, 308) would send the
            # request body, with the client secret, to wherever it points.
            follow_redirects=False,
            async_event_hooks={"response": [stop_at_errors]},
        )

    async def _send(self, method: str, url: str, **options: Any) -> Any:
        """Send one request; return the decoded JSON of a 200 answer."""
        error: GitHubAppError | None = None
        refused: Refused | None = None
        payload: Any = None
        try:
            response = await self._github.arequest(method, url, **options)
            if response.status_code == 200:
                payload = response.json()
            else:
                error = GitHubUnavailableError(f"HTTP {response.status_code}")
        except GitHubException as exc:
            refused = refused_by(exc)
            timed_out = isinstance(exc, RequestTimeout)
            # Connection refused, DNS failure, TLS error, ...
            error = GitHubUnavailableError("timeout" if timed_out else "network error")
        except ValueError:
            error = GitHubUnavailableError("unreadable answer")
        if refused is not None:
            error = _translate(refused)
        if error is not None:
            # Raised OUTSIDE the except block: no link (__context__) to the
            # library exception, which holds the request and its secrets.
            raise error
        return payload

    async def exchange_code(
        self, *, code: str, redirect_uri: str, code_verifier: str, now: datetime
    ) -> UserTokens:
        """Swap a one-time authorization code for the user's tokens."""
        payload = await self._send(
            "POST",
            ACCESS_TOKEN_URL,
            # In the BODY, never in the URL: URLs end up in logs of proxies
            # and servers, bodies do not.
            json={
                "client_id": self._client_id,
                "client_secret": self._client_secret.get_secret_value(),
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
            },
            # Without this GitHub answers in a form-encoded text format.
            headers={"Accept": "application/json"},
        )
        if not isinstance(payload, dict):
            raise GitHubUnavailableError("unexpected answer")
        # GitHub reports a refused code with HTTP 200 and an `error` field.
        if "error" in payload:
            name = payload["error"]
            known = isinstance(name, str) and name in _KNOWN_EXCHANGE_ERRORS
            reason = name if known else "other"
            raise OAuthExchangeError(
                reason, configuration_problem=reason in _CONFIGURATION_ERRORS
            )
        return _tokens_from(payload, now)

    async def refresh_tokens(
        self, *, refresh_token: SecretStr, now: datetime
    ) -> UserTokens:
        """Swap a refresh token for a new access token AND a new refresh token.

        GitHub accepts a refresh token ONCE: after this call the old
        refresh token and the old access token no longer work. So the
        caller must store the answer, and must make sure nobody else uses
        the same refresh token at the same time (see
        ``app.services.user_tokens``). This method never retries: a second
        attempt with the same token could only fail.
        """
        payload = await self._send(
            "POST",
            ACCESS_TOKEN_URL,
            # In the body, like the code exchange: never in a URL.
            json={
                "client_id": self._client_id,
                "client_secret": self._client_secret.get_secret_value(),
                "grant_type": "refresh_token",
                "refresh_token": refresh_token.get_secret_value(),
            },
            headers={"Accept": "application/json"},
        )
        if not isinstance(payload, dict):
            raise GitHubUnavailableError("unexpected answer")
        # Like a refused code: HTTP 200 with an `error` field.
        if "error" in payload:
            name = payload["error"]
            known = isinstance(name, str) and name in _KNOWN_REFRESH_ERRORS
            reason = name if known else "other"
            raise TokenRefreshRefusedError(
                reason, token_is_dead=reason == _DEAD_REFRESH_TOKEN
            )
        return _tokens_from(payload, now)

    async def get_user(self, access_token: SecretStr) -> GitHubUser:
        """Who does this user access token belong to?"""
        payload = await self._send(
            "GET",
            "/user",
            headers={"Authorization": f"Bearer {access_token.get_secret_value()}"},
        )
        try:
            user = GitHubUser.model_validate(payload)
        except ValidationError:
            user = None
        if user is None:
            # Outside the except block: the validation error holds the
            # answer it refused, and is not passed along.
            raise GitHubUnavailableError("unexpected answer")
        return user


def _tokens_from(payload: dict[str, Any], now: datetime) -> UserTokens:
    """Check a token answer and turn its lifetimes into points in time."""
    try:
        answer = _TokenAnswer.model_validate(payload)
    except ValidationError:
        answer = None
    if answer is None or answer.token_type.lower() != "bearer":
        # Outside the except block: the validation error holds the answer.
        raise GitHubUnavailableError("unexpected answer")
    return UserTokens(
        access_token=answer.access_token,
        expires_at=_after(now, answer.expires_in),
        refresh_token=answer.refresh_token,
        refresh_token_expires_at=_after(now, answer.refresh_token_expires_in),
    )


def _after(now: datetime, seconds: int | None) -> datetime | None:
    return None if seconds is None else now + timedelta(seconds=seconds)


def _translate(refused: Refused) -> GitHubAppError:
    """Map an answer that is an error to one of ours."""
    if refused.status == 401:
        return UserTokenRejectedError()
    return refused.unavailable() or GitHubUnavailableError(f"HTTP {refused.status}")
