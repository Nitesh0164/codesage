"""The two halves of a sign-in, with an in-memory state store and a mocked
GitHub. What must never happen is as important as what must."""

import inspect
import io
import json
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr

from app.auth.pkce import code_challenge
from app.core.errors import ServiceUnavailableError
from app.core.logging import configure_logging
from app.github.oauth import GitHubOAuthClient
from app.services.login import (
    GitHubLoginService,
    LoginFailure,
    LoginResult,
    NewSession,
)
from support.oauth import (
    ACCESS_TOKEN_URL,
    BASE_URL,
    CALLBACK_URL,
    CLIENT_ID,
    DUMMY_ACCESS,
    DUMMY_CLIENT_SECRET,
    DUMMY_CODE,
    DUMMY_SESSION,
    GITHUB_USER_ID,
    LEAK_VALUES,
    LOGIN_NAME,
    NOW,
    USER_URL,
    MemoryCompletion,
    MemoryStateStore,
    mock_exchange,
    mock_user,
    query_of,
)


@pytest.fixture
def states() -> MemoryStateStore:
    return MemoryStateStore()


@pytest.fixture
def completions() -> MemoryCompletion:
    return MemoryCompletion()


@pytest.fixture
def logs() -> io.StringIO:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    return buffer


@pytest.fixture
def service(
    states: MemoryStateStore, completions: MemoryCompletion
) -> GitHubLoginService:
    return GitHubLoginService(
        client_id=CLIENT_ID,
        base_url=BASE_URL,
        callback_url=CALLBACK_URL,
        states=states,  # type: ignore[arg-type]
        oauth=GitHubOAuthClient(CLIENT_ID, SecretStr(DUMMY_CLIENT_SECRET)),
        complete=completions,
        clock=lambda: NOW,
    )


async def _finish(
    service: GitHubLoginService, states: MemoryStateStore, **overrides: Any
) -> LoginResult:
    """Finish the newest sign-in the way an honest browser would."""
    issued = states.issued[-1]
    arguments: dict[str, Any] = {
        "code": DUMMY_CODE,
        "state": issued.state,
        "error": None,
        "browser_nonce": issued.browser_nonce,
    }
    arguments.update(overrides)
    return await service.finish(**arguments)


def _events(logs: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in logs.getvalue().splitlines()]


def _assert_no_leak(logs: io.StringIO, states: MemoryStateStore) -> None:
    text = logs.getvalue()
    for value in LEAK_VALUES:
        assert value not in text
    for issued in states.issued:
        assert issued.state not in text
        assert issued.browser_nonce not in text
        assert issued.code_verifier not in text
        assert code_challenge(issued.code_verifier) not in text
    assert LOGIN_NAME not in text


# --- Start -------------------------------------------------------------------


async def test_start_sends_the_browser_to_github_with_state_and_challenge(
    service: GitHubLoginService, states: MemoryStateStore
) -> None:
    started = await service.start("/repos/7")

    issued = states.issued[0]
    assert started.authorize_url.startswith("https://github.com/login/oauth/authorize?")
    assert query_of(started.authorize_url) == {
        "client_id": CLIENT_ID,
        "redirect_uri": CALLBACK_URL,
        "state": issued.state,
        "code_challenge": code_challenge(issued.code_verifier),
        "code_challenge_method": "S256",
    }
    assert started.browser_nonce == issued.browser_nonce
    # The verifier, the cookie value and the client secret stay here.
    for value in (issued.code_verifier, issued.browser_nonce, DUMMY_CLIENT_SECRET):
        assert value not in started.authorize_url
    assert issued.browser_nonce not in repr(started)


@pytest.mark.parametrize(
    ("asked", "remembered"),
    [
        ("/repos/7?tab=runs", "/repos/7?tab=runs"),
        (None, "/"),
        ("https://evil.example", "/"),
        ("//evil.example", "/"),
        ("/%2F%2Fevil.example", "/"),
        ("/\\evil.example", "/"),
        ("/a\r\nb", "/"),
    ],
)
async def test_start_remembers_only_a_safe_path(
    service: GitHubLoginService,
    states: MemoryStateStore,
    asked: str | None,
    remembered: str,
) -> None:
    await service.start(asked)

    (_, pending) = states.entries[states.issued[0].state]
    assert pending.next_path == remembered


async def test_start_never_puts_the_wanted_path_into_the_github_url(
    service: GitHubLoginService,
) -> None:
    started = await service.start("/repos/7")

    # The callback URL must match the registered one exactly; `next` waits
    # in the state entry instead.
    assert "repos" not in started.authorize_url


async def test_start_without_the_state_store_is_refused(
    service: GitHubLoginService, states: MemoryStateStore, logs: io.StringIO
) -> None:
    states.fail = True

    with pytest.raises(ServiceUnavailableError) as caught:
        await service.start("/")

    assert caught.value.__context__ is None
    (event,) = _events(logs)
    assert event["event"] == "github_login_unavailable"
    assert event["error_type"] == "ConnectionError"
    assert "redis is down" not in logs.getvalue()


# --- Finish: success -----------------------------------------------------------


async def test_finish_confirms_the_identity_and_returns_to_the_wanted_page(
    service: GitHubLoginService,
    states: MemoryStateStore,
    completions: MemoryCompletion,
    http_mock: respx.MockRouter,
    logs: io.StringIO,
) -> None:
    exchange = mock_exchange(http_mock)
    profile = mock_user(http_mock)
    await service.start("/repos/7?tab=runs")

    result = await _finish(service, states)

    assert result.redirect_url == f"{BASE_URL}/repos/7?tab=runs"
    assert result.failure is None
    # The new session leaves the service here and nowhere else.
    assert result.session == NewSession(token=DUMMY_SESSION, max_age_seconds=3600)
    # The exchange used this sign-in's verifier and the registered URL.
    sent = json.loads(exchange.calls.last.request.content)
    assert sent["code"] == DUMMY_CODE
    assert sent["code_verifier"] == states.issued[0].code_verifier
    assert sent["redirect_uri"] == CALLBACK_URL
    assert profile.calls.last.request.headers["authorization"] == (
        f"Bearer {DUMMY_ACCESS}"
    )
    # The hook for Phase 2.2 received the identity and the tokens.
    ((user, tokens, previous),) = completions.calls
    assert previous is None
    assert (user.id, user.login) == (GITHUB_USER_ID, LOGIN_NAME)
    assert tokens.access_token.get_secret_value() == DUMMY_ACCESS
    # Logged: the id. Not logged: anything else.
    events = _events(logs)
    assert [event["event"] for event in events] == [
        "github_login_started",
        "github_login_verified",
    ]
    assert events[1]["github_user_id"] == GITHUB_USER_ID
    _assert_no_leak(logs, states)


def test_no_sign_in_without_a_completion_step() -> None:
    # A sign-in that is confirmed and then written down nowhere would be a
    # silent failure, so the step has no default.
    parameter = inspect.signature(GitHubLoginService.__init__).parameters["complete"]

    assert parameter.default is inspect.Parameter.empty


async def test_browsers_previous_session_is_handed_to_the_completion(
    service: GitHubLoginService,
    states: MemoryStateStore,
    completions: MemoryCompletion,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    await service.start("/")

    await _finish(service, states, previous_session="old-session-cookie-value")

    # Passed through untouched: whether it is a real session is decided
    # where the database is.
    assert completions.calls[0][2] == "old-session-cookie-value"


@pytest.mark.parametrize(
    "problem",
    [ConnectionError(f"database down {DUMMY_ACCESS}"), RuntimeError("boom"), OSError()],
)
async def test_sign_in_that_cannot_be_written_down_fails_without_a_session(
    service: GitHubLoginService,
    states: MemoryStateStore,
    completions: MemoryCompletion,
    http_mock: respx.MockRouter,
    logs: io.StringIO,
    problem: Exception,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    completions.fail = problem
    await service.start("/repos/7")

    result = await _finish(service, states)

    # Not signed in, not half signed in: no session, and "try again".
    assert result.session is None
    assert result.failure is LoginFailure.UNAVAILABLE
    assert result.redirect_url == f"{BASE_URL}/login?error=unavailable"
    event = _events(logs)[-1]
    assert event["event"] == "github_login_failed"
    assert (event["step"], event["error_type"]) == ("complete", type(problem).__name__)
    assert "github_login_verified" not in logs.getvalue()
    # The exception's own text is not logged.
    assert "database down" not in logs.getvalue()
    _assert_no_leak(logs, states)


@pytest.mark.parametrize(
    "overrides",
    [
        {"state": "x" * 43},
        {"browser_nonce": None},
        {"error": "access_denied"},
        {"code": None},
    ],
)
async def test_failed_sign_in_never_carries_a_session(
    service: GitHubLoginService,
    states: MemoryStateStore,
    completions: MemoryCompletion,
    http_mock: respx.MockRouter,
    overrides: dict[str, Any],
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    await service.start("/")

    result = await _finish(service, states, **overrides)

    assert result.failure is not None
    assert result.session is None
    assert completions.calls == []


async def test_result_holds_no_token_and_no_profile(
    service: GitHubLoginService,
    states: MemoryStateStore,
    http_mock: respx.MockRouter,
) -> None:
    mock_exchange(http_mock)
    mock_user(http_mock)
    await service.start("/")

    result = await _finish(service, states)

    # Printing the result (a log line, a debugger, an error report) shows
    # neither the session token nor anything about the user.
    text = repr(result)
    for value in (*LEAK_VALUES, DUMMY_SESSION, LOGIN_NAME, str(GITHUB_USER_ID)):
        assert value not in text


# --- Finish: the state -----------------------------------------------------------


async def test_state_is_single_use(
    service: GitHubLoginService,
    states: MemoryStateStore,
    completions: MemoryCompletion,
    http_mock: respx.MockRouter,
) -> None:
    exchange = mock_exchange(http_mock)
    mock_user(http_mock)
    await service.start("/")

    first = await _finish(service, states)
    second = await _finish(service, states)

    assert first.failure is None
    assert second.failure is LoginFailure.STATE_INVALID
    assert second.redirect_url == f"{BASE_URL}/login?error=state_invalid"
    # The replay reached neither GitHub nor the completion hook.
    assert exchange.call_count == 1
    assert len(completions.calls) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"state": None},
        {"state": ""},
        {"state": "x" * 43},
        {"browser_nonce": None},
        {"browser_nonce": "y" * 43},
    ],
)
async def test_wrong_state_or_browser_stops_before_github(
    service: GitHubLoginService,
    states: MemoryStateStore,
    completions: MemoryCompletion,
    http_mock: respx.MockRouter,
    logs: io.StringIO,
    overrides: dict[str, Any],
) -> None:
    exchange = mock_exchange(http_mock)
    await service.start("/repos/7")

    result = await _finish(service, states, **overrides)

    assert result.failure is LoginFailure.STATE_INVALID
    # Never to the page the (unverified) sign-in asked for.
    assert result.redirect_url == f"{BASE_URL}/login?error=state_invalid"
    assert exchange.call_count == 0
    assert completions.calls == []
    _assert_no_leak(logs, states)


async def test_state_is_used_up_even_when_github_reports_an_error(
    service: GitHubLoginService, states: MemoryStateStore
) -> None:
    await service.start("/")

    await _finish(service, states, code=None, error="access_denied")

    assert states.entries == {}


async def test_unreachable_state_store_at_the_callback_is_a_redirect(
    service: GitHubLoginService,
    states: MemoryStateStore,
    http_mock: respx.MockRouter,
    logs: io.StringIO,
) -> None:
    exchange = mock_exchange(http_mock)
    await service.start("/")
    states.fail = True

    result = await _finish(service, states)

    assert result.failure is LoginFailure.UNAVAILABLE
    assert exchange.call_count == 0
    assert "redis is down" not in logs.getvalue()


# --- Finish: GitHub says no ------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "failure"),
    [
        ("access_denied", LoginFailure.ACCESS_DENIED),
        ("application_suspended", LoginFailure.GITHUB_ERROR),
        ("redirect_uri_mismatch", LoginFailure.GITHUB_ERROR),
        ("<script>alert(1)</script>", LoginFailure.GITHUB_ERROR),
        ("", LoginFailure.GITHUB_ERROR),
    ],
)
async def test_error_from_github_is_mapped_to_a_fixed_word(
    service: GitHubLoginService,
    states: MemoryStateStore,
    http_mock: respx.MockRouter,
    logs: io.StringIO,
    error: str,
    failure: LoginFailure,
) -> None:
    exchange = mock_exchange(http_mock)
    await service.start("/")

    # Even with a code present: an error wins.
    result = await _finish(service, states, error=error)

    assert result.failure is failure
    assert result.redirect_url == f"{BASE_URL}/login?error={failure.value}"
    assert exchange.call_count == 0
    # What GitHub (or whoever) wrote is neither reflected nor logged.
    assert "script" not in result.redirect_url + logs.getvalue()


@pytest.mark.parametrize("code", [None, "", "a b", "x" * 257, "a\nb", "a&b=c", "é"])
async def test_missing_or_odd_code_is_not_sent_to_github(
    service: GitHubLoginService,
    states: MemoryStateStore,
    http_mock: respx.MockRouter,
    code: str | None,
) -> None:
    exchange = mock_exchange(http_mock)
    await service.start("/")

    result = await _finish(service, states, code=code)

    assert result.failure is LoginFailure.GITHUB_ERROR
    assert exchange.call_count == 0


@pytest.mark.parametrize(
    ("name", "configuration_problem", "level"),
    [
        ("bad_verification_code", False, "warning"),
        ("incorrect_client_credentials", True, "error"),
        ("redirect_uri_mismatch", True, "error"),
    ],
)
async def test_refused_code_fails_the_sign_in(
    service: GitHubLoginService,
    states: MemoryStateStore,
    completions: MemoryCompletion,
    http_mock: respx.MockRouter,
    logs: io.StringIO,
    name: str,
    configuration_problem: bool,
    level: str,
) -> None:
    mock_exchange(http_mock, {"error": name, "error_description": DUMMY_CODE})
    profile = mock_user(http_mock)
    await service.start("/repos/7")

    result = await _finish(service, states)

    assert result.failure is LoginFailure.GITHUB_ERROR
    assert result.redirect_url == f"{BASE_URL}/login?error=github_error"
    assert profile.call_count == 0
    assert completions.calls == []
    event = _events(logs)[-1]
    assert event["event"] == "github_login_failed"
    assert (event["step"], event["reason"]) == ("exchange", name)
    assert event["configuration_problem"] is configuration_problem
    # A wrong client secret is the operator's problem and logged as such.
    assert event["level"] == level
    _assert_no_leak(logs, states)


@pytest.mark.parametrize(
    ("exchange", "profile", "failure", "step"),
    [
        (httpx.Response(503), None, LoginFailure.UNAVAILABLE, "exchange"),
        (httpx.ConnectTimeout("slow"), None, LoginFailure.UNAVAILABLE, "exchange"),
        (None, httpx.Response(500), LoginFailure.UNAVAILABLE, "profile"),
        (None, httpx.Response(401), LoginFailure.GITHUB_ERROR, "profile"),
        (
            None,
            httpx.Response(200, json={"id": "x"}),
            LoginFailure.UNAVAILABLE,
            "profile",
        ),
    ],
)
async def test_github_trouble_fails_the_sign_in_without_a_trace_of_the_tokens(
    service: GitHubLoginService,
    states: MemoryStateStore,
    completions: MemoryCompletion,
    http_mock: respx.MockRouter,
    logs: io.StringIO,
    exchange: Any,
    profile: Any,
    failure: LoginFailure,
    step: str,
) -> None:
    for url, method, answer in (
        (ACCESS_TOKEN_URL, "POST", exchange),
        (USER_URL, "GET", profile),
    ):
        if answer is None:
            continue
        route = http_mock.route(method=method, url=url)
        if isinstance(answer, Exception):
            route.mock(side_effect=answer)
        else:
            route.mock(return_value=answer)
    if exchange is None:
        mock_exchange(http_mock)
    await service.start("/repos/7")

    result = await _finish(service, states)

    assert result.failure is failure
    assert result.redirect_url == f"{BASE_URL}/login?error={failure.value}"
    assert completions.calls == []
    assert _events(logs)[-1]["step"] == step
    _assert_no_leak(logs, states)


def test_failure_words_are_fixed_and_url_safe() -> None:
    assert {failure.value for failure in LoginFailure} == {
        "state_invalid",
        "access_denied",
        "github_error",
        "unavailable",
        "signups_closed",
    }
