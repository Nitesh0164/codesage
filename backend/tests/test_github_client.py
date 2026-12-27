"""The HTTP layer: what is sent to GitHub and how every answer is handled.

GitHub is mocked with respx; no request leaves the machine and no Redis is
needed here.
"""

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric import rsa

from app import __version__
from app.core.config import Settings
from app.github.app_jwt import create_app_jwt
from app.github.app_key import AppPrivateKey
from app.github.client import GITHUB_API_URL, GitHubAppClient
from app.github.errors import (
    GitHubAppAuthenticationError,
    GitHubAppError,
    GitHubUnavailableError,
    InstallationAccessDeniedError,
    InstallationNotFoundError,
)
from app.github.tokens import UNRESTRICTED, TokenScope
from support.github import (
    API,
    CLIENT_ID,
    DUMMY_TOKEN,
    NOW,
    mock_token,
    sent_jwt,
    token_answer,
    token_url,
    verified_claims,
)


@pytest.fixture
def app_jwt(app_private_key: AppPrivateKey) -> str:
    return create_app_jwt(app_private_key, CLIENT_ID, NOW)


@pytest.fixture
def client() -> GitHubAppClient:
    return GitHubAppClient()


# --- The request ---------------------------------------------------------------


async def test_token_request_is_a_post_with_the_jwt_as_bearer(
    client: GitHubAppClient,
    app_jwt: str,
    http_mock: respx.MockRouter,
    rsa_private_key: rsa.RSAPrivateKey,
) -> None:
    route = mock_token(http_mock, installation_id=42)

    token = await client.create_installation_token(app_jwt, 42, UNRESTRICTED, NOW)

    request = route.calls.last.request
    assert request.method == "POST"
    assert str(request.url) == f"{API}/app/installations/42/access_tokens"
    assert verified_claims(sent_jwt(request), rsa_private_key)["iss"] == CLIENT_ID
    assert request.headers["user-agent"] == f"codesage/{__version__}"
    assert "github" in request.headers["accept"]
    # Unrestricted: no body, so GitHub applies no restriction.
    assert request.content == b""

    assert token.installation_id == 42
    assert token.scope == UNRESTRICTED
    assert token.token.get_secret_value() == DUMMY_TOKEN
    assert token.expires_at == NOW + timedelta(hours=1)


async def test_restricted_scope_is_sent_in_the_body(
    client: GitHubAppClient, app_jwt: str, http_mock: respx.MockRouter
) -> None:
    route = mock_token(http_mock)
    scope = TokenScope.of(repository_ids=[9, 3], permissions={"contents": "read"})

    token = await client.create_installation_token(app_jwt, 42, scope, NOW)

    assert json.loads(route.calls.last.request.content) == {
        "repository_ids": [3, 9],
        "permissions": {"contents": "read"},
    }
    # The token remembers the scope it was requested with.
    assert token.scope == scope


def test_github_address_is_a_constant_not_a_setting() -> None:
    assert GITHUB_API_URL == "https://api.github.com"
    # No setting may redirect requests that carry credentials.
    for name in Settings.model_fields:
        assert "github_api" not in name
        # `app_base_url` is CodeSage's OWN address in the browser. Nothing
        # with a credential is ever sent to it; it only builds redirects.
        assert "base_url" not in name or name == "app_base_url"
        assert "authorize_url" not in name
        assert "access_token_url" not in name


async def test_unmocked_request_cannot_leave_the_machine(
    client: GitHubAppClient, app_jwt: str
) -> None:
    # No route registered: the autouse http_mock fixture must stop the call,
    # and the client reports it as "GitHub unavailable".
    with pytest.raises(GitHubUnavailableError, match="network error"):
        await client.create_installation_token(app_jwt, 42, UNRESTRICTED, NOW)


# --- Failures ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "headers", "expected", "text"),
    [
        (401, {}, GitHubAppAuthenticationError, "rejected the App JWT"),
        (404, {}, InstallationNotFoundError, "installation 42 was not found"),
        (403, {}, InstallationAccessDeniedError, "HTTP 403"),
        (422, {}, InstallationAccessDeniedError, "HTTP 422"),
        (500, {}, GitHubUnavailableError, "HTTP 500"),
        (503, {}, GitHubUnavailableError, "HTTP 503"),
        (403, {"retry-after": "30"}, GitHubUnavailableError, "rate limited"),
        (429, {"retry-after": "30"}, GitHubUnavailableError, "rate limited"),
        (400, {}, GitHubAppError, "HTTP 400"),
    ],
)
async def test_error_answers_become_our_own_errors(
    client: GitHubAppClient,
    app_jwt: str,
    http_mock: respx.MockRouter,
    status: int,
    headers: dict[str, str],
    expected: type[GitHubAppError],
    text: str,
) -> None:
    # A body that must never be copied into our error.
    body = {"message": f"Bad credentials for {app_jwt}", "detail": DUMMY_TOKEN}
    http_mock.post(token_url(42)).mock(
        return_value=httpx.Response(status, json=body, headers=headers)
    )

    with pytest.raises(GitHubAppError) as caught:
        await client.create_installation_token(app_jwt, 42, UNRESTRICTED, NOW)

    error = caught.value
    assert type(error) is expected
    assert text in str(error)
    assert app_jwt not in str(error)
    assert DUMMY_TOKEN not in str(error)
    assert "Bad credentials" not in str(error)
    # No link back to the library exception, which holds the request and
    # therefore the Authorization header.
    assert error.__cause__ is None
    assert error.__context__ is None


async def test_rate_limit_error_carries_the_wait_time(
    client: GitHubAppClient, app_jwt: str, http_mock: respx.MockRouter
) -> None:
    http_mock.post(token_url(42)).mock(
        return_value=httpx.Response(429, json={}, headers={"retry-after": "30"})
    )

    with pytest.raises(GitHubUnavailableError) as caught:
        await client.create_installation_token(app_jwt, 42, UNRESTRICTED, NOW)

    assert caught.value.retry_after_seconds == 30


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (httpx.ConnectTimeout("timed out"), "timeout"),
        (httpx.ReadTimeout("timed out"), "timeout"),
        (httpx.ConnectError("connection refused"), "network error"),
    ],
)
async def test_network_failures_are_reported_as_unavailable(
    client: GitHubAppClient,
    app_jwt: str,
    http_mock: respx.MockRouter,
    failure: Exception,
    reason: str,
) -> None:
    route = http_mock.post(token_url(42)).mock(side_effect=failure)

    with pytest.raises(GitHubUnavailableError, match=reason) as caught:
        await client.create_installation_token(app_jwt, 42, UNRESTRICTED, NOW)

    # One attempt only: no hidden retries.
    assert route.call_count == 1
    assert caught.value.__context__ is None


async def test_server_error_is_not_retried_silently(
    client: GitHubAppClient, app_jwt: str, http_mock: respx.MockRouter
) -> None:
    route = http_mock.post(token_url(42)).mock(return_value=httpx.Response(502))

    with pytest.raises(GitHubUnavailableError):
        await client.create_installation_token(app_jwt, 42, UNRESTRICTED, NOW)

    assert route.call_count == 1


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"token": DUMMY_TOKEN},
        {"expires_at": "2026-12-23T13:00:00Z"},
        {"token": "", "expires_at": "2026-12-23T13:00:00Z"},
        {"token": DUMMY_TOKEN, "expires_at": "not a date"},
        # Already expired, and without a time zone.
        {"token": DUMMY_TOKEN, "expires_at": "2026-12-23T11:00:00Z"},
        {"token": DUMMY_TOKEN, "expires_at": "2026-12-23T13:00:00"},
        [],
        "text",
    ],
)
async def test_unexpected_answers_are_refused_without_echoing_them(
    client: GitHubAppClient,
    app_jwt: str,
    http_mock: respx.MockRouter,
    answer: Any,
) -> None:
    http_mock.post(token_url(42)).mock(return_value=httpx.Response(201, json=answer))

    with pytest.raises(GitHubUnavailableError, match="unexpected answer") as caught:
        await client.create_installation_token(app_jwt, 42, UNRESTRICTED, NOW)

    assert DUMMY_TOKEN not in str(caught.value)
    assert caught.value.__context__ is None


async def test_answer_that_is_not_json_is_refused(
    client: GitHubAppClient, app_jwt: str, http_mock: respx.MockRouter
) -> None:
    http_mock.post(token_url(42)).mock(
        return_value=httpx.Response(201, text="<html>proxy error</html>")
    )

    with pytest.raises(GitHubUnavailableError, match="unreadable answer"):
        await client.create_installation_token(app_jwt, 42, UNRESTRICTED, NOW)


async def test_extra_fields_in_the_answer_are_ignored(
    client: GitHubAppClient, app_jwt: str, http_mock: respx.MockRouter
) -> None:
    answer = {**token_answer(), "single_file": None, "new_field_from_2027": [1, 2]}
    http_mock.post(token_url(42)).mock(return_value=httpx.Response(201, json=answer))

    token = await client.create_installation_token(app_jwt, 42, UNRESTRICTED, NOW)

    assert token.token.get_secret_value() == DUMMY_TOKEN


# --- App-level calls used by the manual check ----------------------------------


async def test_get_app_and_list_installations(
    client: GitHubAppClient, app_jwt: str, http_mock: respx.MockRouter
) -> None:
    app_route = http_mock.get(f"{API}/app").mock(
        return_value=httpx.Response(
            200,
            json={
                "slug": "codesage-dev",
                "name": "CodeSage Dev",
                "permissions": {"metadata": "read"},
                "owner": {"login": "someone"},
            },
        )
    )
    http_mock.get(f"{API}/app/installations").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 42,
                    "account": {"login": "someone"},
                    "repository_selection": "selected",
                    "permissions": {"metadata": "read"},
                }
            ],
        )
    )

    info = await client.get_app(app_jwt)
    installations = await client.list_installations(app_jwt)

    assert (info.slug, info.name) == ("codesage-dev", "CodeSage Dev")
    assert sent_jwt(app_route.calls.last.request) == app_jwt
    assert [(item.id, item.repository_selection) for item in installations] == [
        (42, "selected")
    ]


async def test_app_level_404_is_not_reported_as_a_missing_installation(
    client: GitHubAppClient, app_jwt: str, http_mock: respx.MockRouter
) -> None:
    http_mock.get(f"{API}/app").mock(return_value=httpx.Response(404, json={}))

    with pytest.raises(GitHubAppError) as caught:
        await client.get_app(app_jwt)

    assert type(caught.value) is GitHubAppError
    assert "HTTP 404" in str(caught.value)


@pytest.mark.parametrize("answer", [{}, [], {"slug": 1}])
async def test_unexpected_app_answers_are_refused(
    client: GitHubAppClient, app_jwt: str, http_mock: respx.MockRouter, answer: Any
) -> None:
    http_mock.get(f"{API}/app").mock(return_value=httpx.Response(200, json=answer))
    http_mock.get(f"{API}/app/installations").mock(
        return_value=httpx.Response(200, json={"not": "a list"})
    )

    with pytest.raises(GitHubUnavailableError):
        await client.get_app(app_jwt)
    with pytest.raises(GitHubUnavailableError):
        await client.list_installations(app_jwt)
