"""The HTTP calls to GitHub that are made *as the App* (with an App JWT).

This is the only module that imports ``githubkit``. It sends the request,
turns the answer into our own types and turns every failure into one of our
own errors, so nothing from the HTTP layer (headers, bodies, library
exceptions that hold the request) travels further.
"""

from datetime import datetime
from typing import Any

from githubkit import GitHub
from githubkit.exception import GitHubException, RequestTimeout
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError

from app import __version__
from app.github.errors import (
    GitHubAppAuthenticationError,
    GitHubAppError,
    GitHubUnavailableError,
    InstallationAccessDeniedError,
    InstallationNotFoundError,
)
from app.github.rate_limit import APP, RateLimits, Refused, refused_by, stop_at_errors
from app.github.tokens import InstallationToken, TokenScope

# A constant, not a setting, on purpose: every request carries a credential,
# and a configurable address could send it to another host.
GITHUB_API_URL = "https://api.github.com"

REQUEST_TIMEOUT_SECONDS = 10.0


class _AccessTokenResponse(BaseModel):
    """The two fields we use from GitHub's answer; everything else is ignored."""

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    token: SecretStr
    expires_at: datetime


class GitHubAppInfo(BaseModel):
    """Public facts about the App itself (from ``GET /app``)."""

    model_config = ConfigDict(extra="ignore")

    slug: str
    name: str
    permissions: dict[str, str] = {}


class _Account(BaseModel):
    model_config = ConfigDict(extra="ignore")

    login: str


class GitHubInstallationInfo(BaseModel):
    """One installation of the App (from ``GET /app/installations``)."""

    model_config = ConfigDict(extra="ignore")

    id: int
    account: _Account | None = None
    repository_selection: str = "unknown"
    permissions: dict[str, str] = {}


def _bearer(app_jwt: str) -> dict[str, str]:
    # GitHub requires `Bearer` (not `token`) when the credential is a JWT.
    return {"Authorization": f"Bearer {app_jwt}"}


def _translate(refused: Refused, installation_id: int | None) -> GitHubAppError:
    """Map an answer that is an error to one of ours."""
    unavailable = refused.unavailable()
    if unavailable is not None:
        return unavailable
    status = refused.status
    if status == 401:
        return GitHubAppAuthenticationError(
            "GitHub rejected the App JWT (HTTP 401). Check the client id, "
            "the private key and the server clock."
        )
    if installation_id is not None and status == 404:
        return InstallationNotFoundError(installation_id)
    if installation_id is not None and status in (403, 422):
        return InstallationAccessDeniedError(installation_id, status)
    return GitHubAppError(f"Unexpected answer from GitHub (HTTP {status}).")


class GitHubAppClient:
    def __init__(
        self,
        timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
        *,
        limits: RateLimits | None = None,
    ) -> None:
        self._limits = limits or RateLimits()
        self._github = GitHub(
            base_url=GITHUB_API_URL,
            timeout=timeout_seconds,
            user_agent=f"codesage/{__version__}",
            # No HTTP cache: answers that contain credentials are never
            # written anywhere by a library.
            http_cache=False,
            # No silent retries (which may sleep for minutes on a rate
            # limit). Callers decide, see ``rate_limit``.
            auto_retry=False,
            async_event_hooks={"response": [stop_at_errors]},
        )

    async def _send(
        self,
        method: str,
        path: str,
        app_jwt: str,
        *,
        installation_id: int | None = None,
        json: Any | None = None,
    ) -> Any:
        """Send one request and return the decoded JSON answer."""
        await self._limits.ask_first(APP)
        error: GitHubAppError | None = None
        refused: Refused | None = None
        payload: Any = None
        try:
            response = await self._github.arequest(
                method, path, json=json, headers=_bearer(app_jwt)
            )
            payload = response.json()
        except GitHubException as exc:
            refused = refused_by(exc)
            timed_out = isinstance(exc, RequestTimeout)
            # Connection refused, DNS failure, TLS error, ...
            error = GitHubUnavailableError("timeout" if timed_out else "network error")
        except ValueError:
            error = GitHubUnavailableError("unreadable answer")
        if refused is not None:
            await self._limits.remember(APP, refused)
            error = _translate(refused, installation_id)
        if error is not None:
            # Raised OUTSIDE the except block, so the new error has no link
            # (__context__) to the library exception, which holds the request
            # including its Authorization header.
            raise error
        return payload

    async def create_installation_token(
        self,
        app_jwt: str,
        installation_id: int,
        scope: TokenScope,
        now: datetime,
    ) -> InstallationToken:
        """Exchange an App JWT for an installation token of the given scope."""
        payload = await self._send(
            "POST",
            f"/app/installations/{installation_id}/access_tokens",
            app_jwt,
            installation_id=installation_id,
            # No body at all for an unrestricted token.
            json=scope.request_body() or None,
        )
        try:
            parsed = _AccessTokenResponse.model_validate(payload)
        except ValidationError:
            parsed = None
        if (
            parsed is None
            or not parsed.token.get_secret_value()
            or parsed.expires_at.tzinfo is None
            or parsed.expires_at <= now
        ):
            raise GitHubUnavailableError("unexpected answer")
        return InstallationToken(
            installation_id=installation_id,
            scope=scope,
            token=parsed.token,
            expires_at=parsed.expires_at,
        )

    async def get_app(self, app_jwt: str) -> GitHubAppInfo:
        """Who am I? Proves that the client id and the key belong together."""
        payload = await self._send("GET", "/app", app_jwt)
        try:
            return GitHubAppInfo.model_validate(payload)
        except ValidationError:
            raise GitHubUnavailableError("unexpected answer") from None

    async def list_installations(self, app_jwt: str) -> list[GitHubInstallationInfo]:
        """The first page (up to 100) of accounts that installed the App."""
        payload = await self._send("GET", "/app/installations?per_page=100", app_jwt)
        try:
            return [GitHubInstallationInfo.model_validate(item) for item in payload]
        except (ValidationError, TypeError):
            raise GitHubUnavailableError("unexpected answer") from None
