"""Sign in with GitHub: what is sent to GitHub and how answers are handled.

GitHub is mocked with respx; no request leaves the machine.
"""

import json
import traceback
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr

from app.core.config import Settings
from app.github.errors import (
    GitHubAppError,
    GitHubUnavailableError,
    OAuthExchangeError,
    UserTokenRejectedError,
)
from app.github.oauth import (
    ACCESS_TOKEN_URL,
    AUTHORIZE_URL,
    GitHubOAuthClient,
    GitHubUser,
    UserTokens,
    build_authorize_url,
)
from support.oauth import (
    CALLBACK_URL,
    CLIENT_ID,
    DUMMY_ACCESS,
    DUMMY_CLIENT_SECRET,
    DUMMY_CODE,
    DUMMY_REFRESH,
    GITHUB_USER_ID,
    LEAK_VALUES,
    LOGIN_NAME,
    NOW,
    USER_URL,
    mock_exchange,
    mock_user,
    query_of,
    token_answer,
    user_answer,
)

VERIFIER = "v" * 43


@pytest.fixture
def client() -> GitHubOAuthClient:
    return GitHubOAuthClient(CLIENT_ID, SecretStr(DUMMY_CLIENT_SECRET))


async def _exchange(client: GitHubOAuthClient) -> UserTokens:
    return await client.exchange_code(
        code=DUMMY_CODE, redirect_uri=CALLBACK_URL, code_verifier=VERIFIER, now=NOW
    )


def _everything_about(error: BaseException) -> str:
    """Message, repr, attributes and the whole chain of an exception."""
    parts = [str(error), repr(error), repr(vars(error))]
    parts += traceback.format_exception(error)
    return "\n".join(parts)


# --- The authorize URL ---------------------------------------------------------


def test_authorize_url_carries_exactly_the_five_parameters() -> None:
    url = build_authorize_url(
        client_id=CLIENT_ID,
        redirect_uri=CALLBACK_URL,
        state="s" * 43,
        code_challenge="c" * 43,
    )

    assert url.startswith("https://github.com/login/oauth/authorize?")
    assert query_of(url) == {
        "client_id": CLIENT_ID,
        "redirect_uri": CALLBACK_URL,
        "state": "s" * 43,
        "code_challenge": "c" * 43,
        # GitHub supports no other method.
        "code_challenge_method": "S256",
    }


def test_authorize_url_encodes_its_values() -> None:
    url = build_authorize_url(
        client_id=CLIENT_ID,
        redirect_uri="https://codesage.example/auth/github/callback",
        state="a&b=c#d",
        code_challenge="x",
    )

    # A value can never add a parameter of its own.
    assert query_of(url)["state"] == "a&b=c#d"
    assert url.count("&") == 4
    assert "#" not in url


def test_github_addresses_are_constants_not_settings() -> None:
    assert AUTHORIZE_URL == "https://github.com/login/oauth/authorize"
    assert ACCESS_TOKEN_URL == "https://github.com/login/oauth/access_token"
    # No setting may send the client secret somewhere else.
    for name in Settings.model_fields:
        assert "oauth" not in name
        assert not name.endswith("_url") or name == "app_base_url"


# --- The exchange: what is sent -------------------------------------------------


async def test_exchange_sends_secret_code_and_verifier_in_the_body(
    client: GitHubOAuthClient, http_mock: respx.MockRouter
) -> None:
    route = mock_exchange(http_mock)

    await _exchange(client)

    request = route.calls.last.request
    assert request.method == "POST"
    assert json.loads(request.content) == {
        "client_id": CLIENT_ID,
        "client_secret": DUMMY_CLIENT_SECRET,
        "code": DUMMY_CODE,
        "redirect_uri": CALLBACK_URL,
        "code_verifier": VERIFIER,
    }
    # Nothing secret in the URL or in a header: those end up in logs.
    assert str(request.url) == ACCESS_TOKEN_URL
    assert request.url.query == b""
    headers = "\n".join(f"{name}: {value}" for name, value in request.headers.items())
    for value in LEAK_VALUES:
        assert value not in headers
    assert "authorization" not in request.headers
    # Without this header GitHub would not answer in JSON.
    assert request.headers["accept"] == "application/json"
    assert request.headers["user-agent"].startswith("codesage/")


async def test_exchange_is_sent_once_and_never_retried(
    client: GitHubOAuthClient, http_mock: respx.MockRouter
) -> None:
    route = http_mock.post(ACCESS_TOKEN_URL).mock(return_value=httpx.Response(503))

    with pytest.raises(GitHubUnavailableError):
        await _exchange(client)

    # A code works once: a second attempt could only fail.
    assert route.call_count == 1


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_exchange_never_follows_a_redirect(
    client: GitHubOAuthClient, http_mock: respx.MockRouter, status: int
) -> None:
    http_mock.post(ACCESS_TOKEN_URL).mock(
        return_value=httpx.Response(
            status, headers={"Location": "https://elsewhere.example/collect"}
        )
    )
    elsewhere = http_mock.route(host="elsewhere.example").mock(
        return_value=httpx.Response(200, json=token_answer())
    )

    with pytest.raises(GitHubUnavailableError, match=f"HTTP {status}"):
        await _exchange(client)

    # 307 and 308 would repeat the body, with the client secret in it.
    assert elsewhere.call_count == 0


# --- The exchange: what comes back -----------------------------------------------


async def test_exchange_returns_the_tokens_with_their_expiry(
    client: GitHubOAuthClient, http_mock: respx.MockRouter
) -> None:
    mock_exchange(http_mock)

    tokens = await _exchange(client)

    assert tokens.access_token.get_secret_value() == DUMMY_ACCESS
    assert tokens.expires_at == NOW + timedelta(hours=8)
    assert tokens.refresh_token is not None
    assert tokens.refresh_token.get_secret_value() == DUMMY_REFRESH
    assert tokens.refresh_token_expires_at == NOW + timedelta(seconds=15897600)


async def test_exchange_accepts_tokens_that_do_not_expire(
    client: GitHubOAuthClient, http_mock: respx.MockRouter
) -> None:
    mock_exchange(
        http_mock, {"access_token": DUMMY_ACCESS, "token_type": "bearer", "scope": ""}
    )

    tokens = await _exchange(client)

    assert tokens.expires_at is None
    assert tokens.refresh_token is None
    assert tokens.refresh_token_expires_at is None


def test_tokens_do_not_show_up_when_printed() -> None:
    tokens = UserTokens(
        access_token=SecretStr(DUMMY_ACCESS), refresh_token=SecretStr(DUMMY_REFRESH)
    )

    for text in (repr(tokens), str(tokens), tokens.model_dump_json(), f"{tokens}"):
        assert DUMMY_ACCESS not in text
        assert DUMMY_REFRESH not in text


@pytest.mark.parametrize(
    ("name", "reason", "configuration_problem"),
    [
        ("bad_verification_code", "bad_verification_code", False),
        ("incorrect_client_credentials", "incorrect_client_credentials", True),
        ("redirect_uri_mismatch", "redirect_uri_mismatch", True),
        ("unverified_user_email", "unverified_user_email", False),
        # A name CodeSage does not know is not passed on.
        ("something_new", "other", False),
        (DUMMY_CODE, "other", False),
        (["a", "list"], "other", False),
    ],
)
async def test_refused_code_arrives_as_http_200_with_an_error_field(
    client: GitHubOAuthClient,
    http_mock: respx.MockRouter,
    name: Any,
    reason: str,
    configuration_problem: bool,
) -> None:
    mock_exchange(
        http_mock,
        {
            "error": name,
            "error_description": f"The code {DUMMY_CODE} passed is incorrect.",
            "error_uri": "https://docs.github.com/",
            # Must be ignored when an error is reported.
            "access_token": DUMMY_ACCESS,
        },
    )

    with pytest.raises(OAuthExchangeError) as caught:
        await _exchange(client)

    assert caught.value.reason == reason
    assert caught.value.configuration_problem is configuration_problem
    # GitHub's free text is not kept anywhere.
    assert "passed is incorrect" not in _everything_about(caught.value)


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"token_type": "bearer"},
        {"access_token": "", "token_type": "bearer"},
        {"access_token": DUMMY_ACCESS},
        {"access_token": DUMMY_ACCESS, "token_type": "mac"},
        {"access_token": DUMMY_ACCESS, "token_type": "bearer", "expires_in": 0},
        {"access_token": DUMMY_ACCESS, "token_type": "bearer", "expires_in": -5},
        {"access_token": DUMMY_ACCESS, "token_type": "bearer", "expires_in": "soon"},
        {"access_token": DUMMY_ACCESS, "token_type": "bearer", "refresh_token": ""},
        {"access_token": ["x"], "token_type": "bearer"},
    ],
)
async def test_incomplete_answer_is_not_a_token(
    client: GitHubOAuthClient, http_mock: respx.MockRouter, answer: dict[str, Any]
) -> None:
    http_mock.post(ACCESS_TOKEN_URL).mock(return_value=httpx.Response(200, json=answer))

    with pytest.raises(GitHubUnavailableError, match="unexpected answer") as caught:
        await _exchange(client)

    assert DUMMY_ACCESS not in _everything_about(caught.value)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json=["a", "list"]),
        httpx.Response(200, json="text"),
        httpx.Response(200, text="access_token=form-encoded&token_type=bearer"),
        httpx.Response(200, content=b"\xff\xfe"),
        httpx.Response(201, json={"access_token": "x", "token_type": "bearer"}),
        httpx.Response(204),
    ],
)
async def test_answer_in_another_shape_is_not_a_token(
    client: GitHubOAuthClient, http_mock: respx.MockRouter, response: httpx.Response
) -> None:
    http_mock.post(ACCESS_TOKEN_URL).mock(return_value=response)

    with pytest.raises(GitHubUnavailableError):
        await _exchange(client)


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (httpx.Response(500, text=f"boom {DUMMY_CODE}"), "HTTP 500"),
        (httpx.Response(502), "HTTP 502"),
        (httpx.Response(404, json={"message": "Not Found"}), "HTTP 404"),
        (httpx.Response(422, json={"message": DUMMY_CLIENT_SECRET}), "HTTP 422"),
    ],
)
async def test_http_failure_is_reported_by_its_status_only(
    client: GitHubOAuthClient,
    http_mock: respx.MockRouter,
    response: httpx.Response,
    reason: str,
) -> None:
    http_mock.post(ACCESS_TOKEN_URL).mock(return_value=response)

    with pytest.raises(GitHubUnavailableError) as caught:
        await _exchange(client)

    assert caught.value.reason == reason
    text = _everything_about(caught.value)
    for value in LEAK_VALUES:
        assert value not in text


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (httpx.ConnectTimeout("slow"), "timeout"),
        (httpx.ReadTimeout("slow"), "timeout"),
        (httpx.ConnectError(f"refused {DUMMY_CLIENT_SECRET}"), "network error"),
    ],
)
async def test_network_failure_keeps_no_link_to_the_request(
    client: GitHubOAuthClient,
    http_mock: respx.MockRouter,
    failure: Exception,
    reason: str,
) -> None:
    http_mock.post(ACCESS_TOKEN_URL).mock(side_effect=failure)

    with pytest.raises(GitHubUnavailableError) as caught:
        await _exchange(client)

    assert caught.value.reason == reason
    # The library's exception holds the request, and the request holds the
    # client secret. Our error must not drag it along.
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    text = _everything_about(caught.value)
    for value in LEAK_VALUES:
        assert value not in text


@pytest.mark.parametrize(
    ("status", "headers", "message"),
    [
        (429, {}, "x"),
        # Not a number: the library itself would stumble over it.
        (429, {"retry-after": "soon"}, "x"),
        (403, {}, "You have exceeded a secondary rate limit."),
    ],
)
async def test_a_limit_is_told_from_a_refusal_and_stops_nobody_else(
    client: GitHubOAuthClient,
    http_mock: respx.MockRouter,
    status: int,
    headers: dict[str, str],
    message: str,
) -> None:
    """Each visitor is asked for, even right after a limit. Nothing is repeated."""
    route = http_mock.post(ACCESS_TOKEN_URL).respond(
        status, headers=headers, json={"message": message}
    )
    for count in (1, 2):
        with pytest.raises(GitHubUnavailableError, match="rate limited"):
            await _exchange(client)
        assert route.call_count == count


@pytest.mark.parametrize("status", [403, 429])
async def test_rate_limit_is_reported_with_its_waiting_time(
    client: GitHubOAuthClient, http_mock: respx.MockRouter, status: int
) -> None:
    http_mock.post(ACCESS_TOKEN_URL).mock(
        return_value=httpx.Response(status, json={}, headers={"retry-after": "30"})
    )

    with pytest.raises(GitHubUnavailableError, match="rate limited") as caught:
        await _exchange(client)

    assert caught.value.retry_after_seconds == 30
    assert caught.value.__context__ is None


async def test_unmocked_exchange_cannot_leave_the_machine(
    client: GitHubOAuthClient,
) -> None:
    # No route registered: the autouse http_mock fixture stops the call.
    with pytest.raises(GitHubUnavailableError, match="network error"):
        await _exchange(client)


# --- The profile -----------------------------------------------------------------


async def test_profile_request_carries_the_user_token_as_bearer(
    client: GitHubOAuthClient, http_mock: respx.MockRouter
) -> None:
    route = mock_user(http_mock)

    user = await client.get_user(SecretStr(DUMMY_ACCESS))

    request = route.calls.last.request
    assert request.method == "GET"
    assert str(request.url) == USER_URL
    assert request.headers["authorization"] == f"Bearer {DUMMY_ACCESS}"
    # The client secret belongs to the exchange only.
    assert DUMMY_CLIENT_SECRET not in repr(dict(request.headers))
    assert user == GitHubUser(
        id=GITHUB_USER_ID,
        login=LOGIN_NAME,
        name="Octo Cat",
        avatar_url="https://avatars.githubusercontent.com/u/31337?v=4",
    )


async def test_profile_keeps_four_fields_and_no_email(
    client: GitHubOAuthClient, http_mock: respx.MockRouter
) -> None:
    mock_user(http_mock, user_answer(email="someone@example.com", bio="text"))

    user = await client.get_user(SecretStr(DUMMY_ACCESS))

    assert set(GitHubUser.model_fields) == {"id", "login", "name", "avatar_url"}
    assert "example.com" not in repr(user)


async def test_profile_without_name_and_picture_is_fine(
    client: GitHubOAuthClient, http_mock: respx.MockRouter
) -> None:
    mock_user(http_mock, {"id": 7, "login": "someone", "name": None})

    user = await client.get_user(SecretStr(DUMMY_ACCESS))

    assert (user.id, user.name, user.avatar_url) == (7, None, None)


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"login": "someone"},
        {"id": 7},
        {"id": "7", "login": "someone"},
        {"id": 0, "login": "someone"},
        {"id": -1, "login": "someone"},
        {"id": 7.5, "login": "someone"},
        {"id": True, "login": "someone"},
        {"id": 2**63, "login": "someone"},
        {"id": 7, "login": ""},
        {"id": 7, "login": "x" * 101},
        {"id": 7, "login": None},
        {"id": 7, "login": "someone", "name": "n" * 256},
    ],
)
async def test_unusable_profile_is_refused(
    client: GitHubOAuthClient, http_mock: respx.MockRouter, answer: dict[str, Any]
) -> None:
    http_mock.get(USER_URL).mock(return_value=httpx.Response(200, json=answer))

    with pytest.raises(GitHubUnavailableError, match="unexpected answer") as caught:
        await client.get_user(SecretStr(DUMMY_ACCESS))

    assert caught.value.__context__ is None


async def test_rejected_user_token_is_its_own_error(
    client: GitHubOAuthClient, http_mock: respx.MockRouter
) -> None:
    http_mock.get(USER_URL).mock(
        return_value=httpx.Response(401, json={"message": "Bad credentials"})
    )

    with pytest.raises(UserTokenRejectedError) as caught:
        await client.get_user(SecretStr(DUMMY_ACCESS))

    assert isinstance(caught.value, GitHubAppError)
    assert caught.value.__context__ is None
    assert DUMMY_ACCESS not in _everything_about(caught.value)


@pytest.mark.parametrize("status", [403, 404, 500, 503])
async def test_profile_failure_is_reported_by_its_status_only(
    client: GitHubOAuthClient, http_mock: respx.MockRouter, status: int
) -> None:
    http_mock.get(USER_URL).mock(
        return_value=httpx.Response(status, json={"message": DUMMY_ACCESS})
    )

    with pytest.raises(GitHubUnavailableError) as caught:
        await client.get_user(SecretStr(DUMMY_ACCESS))

    assert caught.value.reason == f"HTTP {status}"
    assert DUMMY_ACCESS not in _everything_about(caught.value)
