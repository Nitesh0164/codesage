"""Writing a comment as the App (``app.github.comments``). GitHub is mocked."""

import json
import traceback
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr
from structlog.testing import capture_logs

from app.github.comments import GitHubComments, comment_scope
from app.github.errors import (
    GitHubAppAuthenticationError,
    GitHubAppError,
    GitHubUnavailableError,
    InstallationAccessDeniedError,
)
from app.github.tokens import UNRESTRICTED, InstallationToken, TokenScope
from support.github import API, DUMMY_TOKEN, NOW

REPOSITORY = 701
URL = f"{API}/repositories/{REPOSITORY}/issues/12/comments"
BODY = "body-leak-marker"


def _token(scope: TokenScope | None = None) -> InstallationToken:
    return InstallationToken(
        installation_id=42,
        scope=scope or comment_scope(REPOSITORY),
        token=SecretStr(DUMMY_TOKEN),
        expires_at=NOW + timedelta(hours=1),
    )


async def _comment(token: InstallationToken | None = None, **changes: Any) -> None:
    values = {
        "github_repository_id": REPOSITORY,
        "pull_request_number": 12,
        "body": BODY,
        **changes,
    }
    await GitHubComments().create_comment(token or _token(), **values)


def test_the_scope_is_one_repository_and_one_permission() -> None:
    assert comment_scope(REPOSITORY).request_body() == {
        "repository_ids": [REPOSITORY],
        "permissions": {"pull_requests": "write"},
    }


async def test_one_request_names_the_repository_by_its_id(
    http_mock: respx.MockRouter,
) -> None:
    route = http_mock.post(URL).respond(201, json={"id": 1})

    await _comment()

    (call,) = route.calls
    assert json.loads(call.request.content) == {"body": BODY}
    assert call.request.headers["authorization"] == f"Bearer {DUMMY_TOKEN}"


@pytest.mark.parametrize(
    "scope",
    [
        UNRESTRICTED,
        comment_scope(REPOSITORY + 1),
        TokenScope.of([REPOSITORY]),
        TokenScope.of(None, {"pull_requests": "write"}),
        TokenScope.of([REPOSITORY], {"pull_requests": "write", "contents": "read"}),
        TokenScope.of([REPOSITORY, REPOSITORY + 1], {"pull_requests": "write"}),
    ],
)
async def test_a_token_for_anything_else_is_not_sent(
    http_mock: respx.MockRouter, scope: TokenScope
) -> None:
    with pytest.raises(ValueError, match="not limited to this comment"):
        await _comment(_token(scope))
    assert not http_mock.calls


@pytest.mark.parametrize("number", [0, -1, True, "12", "12/../../x"])
async def test_only_a_number_gets_into_the_address(
    http_mock: respx.MockRouter, number: Any
) -> None:
    with pytest.raises(ValueError, match="pull request number"):
        await _comment(pull_request_number=number)
    assert not http_mock.calls


_LIMITED = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "4102444800"}


@pytest.mark.parametrize(
    ("answer", "error", "status"),
    [
        (httpx.Response(401), GitHubAppAuthenticationError, None),
        (httpx.Response(403), InstallationAccessDeniedError, 403),
        (httpx.Response(404), InstallationAccessDeniedError, 404),
        (httpx.Response(410), InstallationAccessDeniedError, 410),
        (httpx.Response(422), InstallationAccessDeniedError, 422),
        (httpx.Response(403, headers=_LIMITED), GitHubUnavailableError, None),
        (httpx.Response(429, headers={"retry-after": "7"}), GitHubUnavailableError, 7),
        (httpx.Response(500), GitHubUnavailableError, None),
        (httpx.Response(503), GitHubUnavailableError, None),
        # Not followed, and not taken for a success.
        (
            httpx.Response(307, headers={"location": "https://elsewhere.test/"}),
            GitHubUnavailableError,
            None,
        ),
        (httpx.Response(200, json={}), GitHubUnavailableError, None),
        (httpx.ReadTimeout("x"), GitHubUnavailableError, None),
        (httpx.ConnectError("x"), GitHubUnavailableError, None),
    ],
    ids=lambda value: str(getattr(value, "status_code", value)),
)
async def test_every_failure_is_one_of_our_errors_after_one_request(
    http_mock: respx.MockRouter,
    answer: httpx.Response | Exception,
    error: type[GitHubAppError],
    status: int | None,
) -> None:
    if isinstance(answer, httpx.Response) and answer.status_code >= 400:
        answer = httpx.Response(
            answer.status_code,
            headers=answer.headers,
            json={"message": "answer-leak-marker"},
        )
    # With a list the router would fail on a second request.
    route = http_mock.post(URL).mock(side_effect=[answer])

    with capture_logs() as logs, pytest.raises(GitHubAppError) as caught:
        await _comment()

    assert type(caught.value) is error
    if isinstance(caught.value, InstallationAccessDeniedError):
        assert caught.value.status_code == status
    elif isinstance(caught.value, GitHubUnavailableError) and status is not None:
        assert caught.value.retry_after_seconds == status
    assert route.call_count == 1
    # No link to the exception of the library, which holds the request.
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    shown = "".join(traceback.format_exception(caught.value)) + repr(logs)
    for secret in (DUMMY_TOKEN, BODY, "answer-leak-marker"):
        assert secret not in shown
