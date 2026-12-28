"""The two GitHub calls behind the access sync, and the token refresh.

What is sent, how pages are put together, and what every kind of answer
turns into. GitHub is mocked with respx; no request leaves the machine.
"""

import json
import traceback
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr

from app.github.errors import (
    GitHubAppError,
    GitHubUnavailableError,
    ListingTooLargeError,
    TokenRefreshRefusedError,
    UserRequestRefusedError,
    UserTokenRejectedError,
)
from app.github.oauth import ACCESS_TOKEN_URL, GitHubOAuthClient
from app.github.user_api import (
    PER_PAGE,
    GitHubUserClient,
    RepositoryPermissions,
    RequestBudget,
    UserRepository,
)
from support.access import flags_for
from support.installations import LOGIN_MARKER, REPO_NAME_MARKER
from support.oauth import (
    CLIENT_ID,
    DUMMY_ACCESS,
    DUMMY_CLIENT_SECRET,
    DUMMY_REFRESH,
    LEAK_VALUES,
    NOW,
    token_answer,
)

API = "https://api.github.com"
INSTALLATIONS = f"{API}/user/installations"
REPOSITORIES = f"{API}/user/installations/4242/repositories"
TOKEN = SecretStr(DUMMY_ACCESS)


@pytest.fixture
def client() -> GitHubUserClient:
    return GitHubUserClient()


def _budget(requests: int = 40, seconds: float = 90.0) -> RequestBudget:
    return RequestBudget(requests, seconds)


def _everything_about(error: BaseException) -> str:
    """Message, repr, attributes and traceback of an error, as one text."""
    return "\n".join(
        [
            str(error),
            repr(error),
            repr(vars(error)),
            "".join(traceback.format_exception(error)),
        ]
    )


def _repository(repository_id: int, permission: str | None = "read") -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": repository_id,
        "full_name": f"{REPO_NAME_MARKER}/{repository_id}",
        "private": True,
        "owner": {"login": LOGIN_MARKER},
    }
    if permission is not None:
        item["permissions"] = flags_for(permission)
    return item


def _pages(
    router: respx.MockRouter,
    url: str,
    key: str,
    items: list[dict[str, Any]],
    *,
    total: int | None = None,
) -> respx.Route:
    """Answer ``url`` page by page, as GitHub does."""

    def answer(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        size = int(request.url.params["per_page"])
        start = (page - 1) * size
        return httpx.Response(
            200,
            json={
                "total_count": len(items) if total is None else total,
                key: items[start : start + size],
            },
        )

    return router.get(url).mock(side_effect=answer)


# --- What is sent ----------------------------------------------------------------


async def test_listing_carries_the_users_token_and_asks_for_full_pages(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    route = _pages(http_mock, INSTALLATIONS, "installations", [{"id": 4242}])

    found = await client.list_installations(TOKEN, _budget())

    assert [item.id for item in found] == [4242]
    request = route.calls.last.request
    assert request.method == "GET"
    assert request.headers["authorization"] == f"Bearer {DUMMY_ACCESS}"
    assert request.headers["user-agent"].startswith("codesage/")
    # The token travels in a header, never in the address.
    assert DUMMY_ACCESS not in str(request.url)
    assert dict(request.url.params) == {"per_page": "100", "page": "1"}
    assert PER_PAGE == 100


async def test_repository_listing_names_the_installation_in_the_path(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    route = _pages(http_mock, REPOSITORIES, "repositories", [_repository(701)])

    await client.list_installation_repositories(TOKEN, 4242, _budget())

    assert route.calls.last.request.url.path == "/user/installations/4242/repositories"


@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_listing_never_follows_a_redirect(
    client: GitHubUserClient, http_mock: respx.MockRouter, status: int
) -> None:
    http_mock.get(INSTALLATIONS).mock(
        return_value=httpx.Response(
            status, headers={"Location": "https://elsewhere.example/collect"}
        )
    )
    elsewhere = http_mock.route(host="elsewhere.example").mock(
        return_value=httpx.Response(200, json={"total_count": 0, "installations": []})
    )

    with pytest.raises(GitHubUnavailableError, match=f"HTTP {status}"):
        await client.list_installations(TOKEN, _budget())

    # The request carries the user's token: it goes to GitHub or nowhere.
    assert elsewhere.call_count == 0


async def test_failed_listing_is_not_retried(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    route = http_mock.get(INSTALLATIONS).mock(return_value=httpx.Response(502))

    with pytest.raises(GitHubUnavailableError, match="HTTP 502"):
        await client.list_installations(TOKEN, _budget())

    assert route.call_count == 1


# --- Pages ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("count", "requests"), [(0, 1), (1, 1), (99, 1), (100, 1), (101, 2), (250, 3)]
)
async def test_every_page_is_fetched_and_no_page_too_many(
    client: GitHubUserClient, http_mock: respx.MockRouter, count: int, requests: int
) -> None:
    items = [_repository(1000 + n) for n in range(count)]
    route = _pages(http_mock, REPOSITORIES, "repositories", items)
    budget = _budget()

    found = await client.list_installation_repositories(TOKEN, 4242, budget)

    assert [item.id for item in found] == [1000 + n for n in range(count)]
    assert route.call_count == requests
    assert budget.used == requests


async def test_item_that_shows_up_on_two_pages_is_counted_once(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    # The list moved while it was read: the last item of page 1 is also
    # the first item of page 2.
    first = [_repository(n) for n in range(1, 101)]
    second = [_repository(100), _repository(101)]

    def answer(request: httpx.Request) -> httpx.Response:
        page = first if request.url.params["page"] == "1" else second
        return httpx.Response(200, json={"total_count": 101, "repositories": page})

    http_mock.get(REPOSITORIES).mock(side_effect=answer)

    found = await client.list_installation_repositories(TOKEN, 4242, _budget())

    assert len(found) == 101
    assert len({item.id for item in found}) == 101


async def test_fewer_items_than_github_announced_is_not_a_complete_listing(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    _pages(
        http_mock,
        REPOSITORIES,
        "repositories",
        [_repository(n) for n in range(1, 151)],
        total=180,
    )

    with pytest.raises(GitHubUnavailableError) as caught:
        await client.list_installation_repositories(TOKEN, 4242, _budget())

    assert caught.value.reason == "incomplete listing"


async def test_failure_on_a_later_page_returns_nothing_of_the_earlier_ones(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.params["page"] == "2":
            return httpx.Response(500)
        items = [_repository(n) for n in range(1, 101)]
        return httpx.Response(200, json={"total_count": 300, "repositories": items})

    http_mock.get(REPOSITORIES).mock(side_effect=answer)

    with pytest.raises(GitHubUnavailableError, match="HTTP 500"):
        await client.list_installation_repositories(TOKEN, 4242, _budget())


async def test_listing_stops_when_the_request_budget_is_used_up(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    route = _pages(
        http_mock, REPOSITORIES, "repositories", [_repository(n) for n in range(1, 501)]
    )
    budget = _budget(requests=3)

    with pytest.raises(ListingTooLargeError):
        await client.list_installation_repositories(TOKEN, 4242, budget)

    # Three requests were allowed and made; the fourth was refused.
    assert route.call_count == 3
    assert budget.used == 3


async def test_one_budget_is_shared_by_all_listings_of_a_sync(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    _pages(http_mock, INSTALLATIONS, "installations", [{"id": 4242}])
    repositories = _pages(http_mock, REPOSITORIES, "repositories", [_repository(701)])
    budget = _budget(requests=2)

    await client.list_installations(TOKEN, budget)
    await client.list_installation_repositories(TOKEN, 4242, budget)
    with pytest.raises(ListingTooLargeError):
        await client.list_installation_repositories(TOKEN, 4242, budget)

    assert repositories.call_count == 1


def test_budget_also_ends_when_its_time_is_up() -> None:
    now = [100.0]
    budget = RequestBudget(10, 5.0, timer=lambda: now[0])

    budget.spend()
    now[0] = 104.9
    budget.spend()
    now[0] = 105.0
    with pytest.raises(ListingTooLargeError):
        budget.spend()

    assert budget.used == 2


# --- Permissions --------------------------------------------------------------------


@pytest.mark.parametrize("permission", ["read", "triage", "write", "maintain", "admin"])
async def test_the_highest_role_github_reports_is_the_permission(
    client: GitHubUserClient, http_mock: respx.MockRouter, permission: str
) -> None:
    _pages(http_mock, REPOSITORIES, "repositories", [_repository(701, permission)])

    (found,) = await client.list_installation_repositories(TOKEN, 4242, _budget())

    assert found.permission() == permission


@pytest.mark.parametrize(
    ("flags", "permission"),
    [
        ({}, None),
        ({"admin": False, "push": False, "pull": False}, None),
        # Older answers have three flags only.
        ({"admin": False, "push": False, "pull": True}, "read"),
        ({"admin": False, "push": True, "pull": True}, "write"),
        ({"admin": True, "push": True, "pull": True}, "admin"),
        # A flag we do not know grants nothing.
        ({"owner": True}, None),
    ],
)
def test_missing_flags_count_as_no_permission(
    flags: dict[str, bool], permission: str | None
) -> None:
    assert RepositoryPermissions.model_validate(flags).highest() == permission


@pytest.mark.parametrize("permissions", ["absent", None])
def test_repository_without_permissions_has_none(permissions: Any) -> None:
    item: dict[str, Any] = {"id": 701}
    if permissions != "absent":
        item["permissions"] = permissions

    assert UserRepository.model_validate(item).permission() is None


@pytest.mark.parametrize("flag", ["yes", 1, "true", "admin"])
async def test_flag_that_is_not_a_real_boolean_makes_the_answer_unusable(
    client: GitHubUserClient, http_mock: respx.MockRouter, flag: Any
) -> None:
    # "admin": "yes" must never be read as admin.
    item = {"id": 701, "permissions": {"admin": flag, "pull": True}}
    _pages(http_mock, REPOSITORIES, "repositories", [item])

    with pytest.raises(GitHubUnavailableError, match="unexpected answer"):
        await client.list_installation_repositories(TOKEN, 4242, _budget())


async def test_only_ids_and_permissions_are_kept(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    _pages(http_mock, REPOSITORIES, "repositories", [_repository(701, "admin")])

    (found,) = await client.list_installation_repositories(TOKEN, 4242, _budget())

    assert set(type(found).model_fields) == {"id", "permissions"}
    assert REPO_NAME_MARKER not in repr(found)
    assert LOGIN_MARKER not in repr(found)


# --- Answers that are not a listing ---------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        [],
        "text",
        {},
        {"total_count": 1},
        {"repositories": []},
        {"total_count": "1", "repositories": []},
        {"total_count": -1, "repositories": []},
        {"total_count": 1, "repositories": {"id": 701}},
        {"total_count": 1, "repositories": [{"id": "701"}]},
        {"total_count": 1, "repositories": [{"id": 0}]},
        {"total_count": 1, "repositories": [{"id": True}]},
        {"total_count": 1, "repositories": [{"name": "no-id"}]},
    ],
)
async def test_answer_in_another_shape_is_refused_as_a_whole(
    client: GitHubUserClient, http_mock: respx.MockRouter, payload: Any
) -> None:
    http_mock.get(REPOSITORIES).mock(return_value=httpx.Response(200, json=payload))

    with pytest.raises(GitHubUnavailableError) as caught:
        await client.list_installation_repositories(TOKEN, 4242, _budget())

    assert caught.value.reason == "unexpected answer"
    # The refused answer is not carried along in the error.
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


async def test_answer_that_is_not_json_is_unreadable(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    http_mock.get(INSTALLATIONS).mock(
        return_value=httpx.Response(200, content=b"<html>maintenance</html>")
    )

    with pytest.raises(GitHubUnavailableError, match="unreadable answer"):
        await client.list_installations(TOKEN, _budget())


async def test_suspended_installation_is_reported_as_suspended(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    _pages(
        http_mock,
        INSTALLATIONS,
        "installations",
        [
            {"id": 1, "suspended_at": None},
            {"id": 2, "suspended_at": "2026-12-01T10:00:00Z"},
            {"id": 3},
        ],
    )

    found = await client.list_installations(TOKEN, _budget())

    assert [(item.id, item.suspended_at is not None) for item in found] == [
        (1, False),
        (2, True),
        (3, False),
    ]


# --- Errors ---------------------------------------------------------------------------


async def test_rejected_token_is_its_own_error(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    http_mock.get(INSTALLATIONS).mock(
        return_value=httpx.Response(401, json={"message": "Bad credentials"})
    )

    with pytest.raises(UserTokenRejectedError) as caught:
        await client.list_installations(TOKEN, _budget())

    assert DUMMY_ACCESS not in _everything_about(caught.value)
    assert caught.value.__context__ is None


@pytest.mark.parametrize("status", [403, 404])
async def test_forbidden_and_not_found_are_refusals_not_outages(
    client: GitHubUserClient, http_mock: respx.MockRouter, status: int
) -> None:
    http_mock.get(REPOSITORIES).mock(
        return_value=httpx.Response(status, json={"message": "Not Found"})
    )

    with pytest.raises(UserRequestRefusedError) as caught:
        await client.list_installation_repositories(TOKEN, 4242, _budget())

    assert caught.value.status_code == status


@pytest.mark.parametrize(
    ("status", "headers", "seconds"),
    [
        (403, {"retry-after": "30"}, 30),
        (429, {"retry-after": "120"}, 120),
        (429, {}, None),
    ],
)
async def test_rate_limit_is_reported_with_the_time_github_asks_for(
    client: GitHubUserClient,
    http_mock: respx.MockRouter,
    status: int,
    headers: dict[str, str],
    seconds: int | None,
) -> None:
    route = http_mock.get(INSTALLATIONS).mock(
        return_value=httpx.Response(status, json={}, headers=headers)
    )

    with pytest.raises(GitHubUnavailableError) as caught:
        await client.list_installations(TOKEN, _budget())

    assert caught.value.reason == "rate limited"
    assert caught.value.retry_after_seconds == seconds
    # Reported to the caller at once. The client does not sleep and retry.
    assert route.call_count == 1


async def test_used_up_hourly_limit_is_a_rate_limit_not_a_refusal(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    # GitHub's primary limit: 403 with the remaining count at zero. It
    # must not be mistaken for "this user may not see the installation".
    http_mock.get(REPOSITORIES).mock(
        return_value=httpx.Response(
            403,
            json={"message": "API rate limit exceeded"},
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "0"},
        )
    )

    with pytest.raises(GitHubUnavailableError) as caught:
        await client.list_installation_repositories(TOKEN, 4242, _budget())

    assert caught.value.reason == "rate limited"
    assert caught.value.retry_after_seconds == 0


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (httpx.ConnectTimeout("slow"), "timeout"),
        (httpx.ReadTimeout("slow"), "timeout"),
        (httpx.ConnectError(f"refused {DUMMY_ACCESS}"), "network error"),
    ],
)
async def test_network_failure_keeps_no_link_to_the_request(
    client: GitHubUserClient,
    http_mock: respx.MockRouter,
    failure: Exception,
    reason: str,
) -> None:
    http_mock.get(INSTALLATIONS).mock(side_effect=failure)

    with pytest.raises(GitHubUnavailableError) as caught:
        await client.list_installations(TOKEN, _budget())

    assert caught.value.reason == reason
    # The library's exception holds the request with its Authorization
    # header. Our error must not drag it along.
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert DUMMY_ACCESS not in _everything_about(caught.value)


async def test_unmocked_listing_cannot_leave_the_machine(
    client: GitHubUserClient,
) -> None:
    with pytest.raises(GitHubAppError):
        await client.list_installations(TOKEN, _budget())


# --- The development command's listings -----------------------------------------------


async def test_detailed_listings_carry_what_an_installation_event_needs(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    installation = {
        "id": 4242,
        "account": {"id": 9001, "login": LOGIN_MARKER, "type": "User"},
        "repository_selection": "selected",
        "updated_at": "2026-12-01T12:00:00Z",
        "suspended_at": None,
    }
    _pages(http_mock, INSTALLATIONS, "installations", [installation])
    _pages(http_mock, REPOSITORIES, "repositories", [_repository(701)])
    budget = _budget()

    (described,) = await client.describe_installations(TOKEN, budget)
    (repository,) = await client.describe_installation_repositories(TOKEN, 4242, budget)

    assert described.model_dump(mode="json") == installation
    assert repository.model_dump(mode="json") == {
        "id": 701,
        "full_name": f"{REPO_NAME_MARKER}/701",
        "private": True,
    }
    assert budget.used == 2


# --- Token refresh --------------------------------------------------------------------


@pytest.fixture
def oauth() -> GitHubOAuthClient:
    return GitHubOAuthClient(CLIENT_ID, SecretStr(DUMMY_CLIENT_SECRET))


async def _refresh(oauth: GitHubOAuthClient) -> Any:
    return await oauth.refresh_tokens(refresh_token=SecretStr(DUMMY_REFRESH), now=NOW)


def _new_pair() -> dict[str, Any]:
    return token_answer(
        access_token="dummy-test-only-next-access",  # noqa: S106
        refresh_token="dummy-test-only-next-refresh",  # noqa: S106
    )


async def test_refresh_sends_the_grant_in_the_body_and_nothing_in_the_address(
    oauth: GitHubOAuthClient, http_mock: respx.MockRouter
) -> None:
    route = http_mock.post(ACCESS_TOKEN_URL).mock(
        return_value=httpx.Response(200, json=_new_pair())
    )

    await _refresh(oauth)

    request = route.calls.last.request
    assert json.loads(request.content) == {
        "client_id": CLIENT_ID,
        "client_secret": DUMMY_CLIENT_SECRET,
        "grant_type": "refresh_token",
        "refresh_token": DUMMY_REFRESH,
    }
    # URLs end up in logs of servers and proxies; bodies do not.
    assert str(request.url) == ACCESS_TOKEN_URL
    assert request.url.query == b""
    headers = "\n".join(f"{name}: {value}" for name, value in request.headers.items())
    for value in LEAK_VALUES:
        assert value not in headers
    assert request.headers["accept"] == "application/json"


async def test_refresh_returns_the_new_pair_with_its_expiry(
    oauth: GitHubOAuthClient, http_mock: respx.MockRouter
) -> None:
    http_mock.post(ACCESS_TOKEN_URL).mock(
        return_value=httpx.Response(200, json=_new_pair())
    )

    tokens = await _refresh(oauth)

    assert tokens.access_token.get_secret_value() == "dummy-test-only-next-access"
    assert tokens.refresh_token.get_secret_value() == "dummy-test-only-next-refresh"
    assert (tokens.expires_at - NOW).total_seconds() == 28800
    assert (tokens.refresh_token_expires_at - NOW).total_seconds() == 15897600
    assert "dummy-test-only-next" not in repr(tokens)


@pytest.mark.parametrize("status", [500, 502, 503])
async def test_refresh_is_sent_once_and_never_retried(
    oauth: GitHubOAuthClient, http_mock: respx.MockRouter, status: int
) -> None:
    route = http_mock.post(ACCESS_TOKEN_URL).mock(return_value=httpx.Response(status))

    with pytest.raises(GitHubUnavailableError):
        await _refresh(oauth)

    # A refresh token works once. If GitHub did process the first request,
    # a second one with the same token could only fail.
    assert route.call_count == 1


@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_refresh_never_follows_a_redirect(
    oauth: GitHubOAuthClient, http_mock: respx.MockRouter, status: int
) -> None:
    http_mock.post(ACCESS_TOKEN_URL).mock(
        return_value=httpx.Response(
            status, headers={"Location": "https://elsewhere.example/collect"}
        )
    )
    elsewhere = http_mock.route(host="elsewhere.example").mock(
        return_value=httpx.Response(200, json=_new_pair())
    )

    with pytest.raises(GitHubUnavailableError, match=f"HTTP {status}"):
        await _refresh(oauth)

    assert elsewhere.call_count == 0


@pytest.mark.parametrize(
    ("answer", "reason", "dead"),
    [
        ({"error": "bad_refresh_token"}, "bad_refresh_token", True),
        (
            {
                "error": "bad_refresh_token",
                "error_description": "The token is incorrect or expired.",
            },
            "bad_refresh_token",
            True,
        ),
        # Our own configuration is wrong: not the user's token's fault.
        (
            {"error": "incorrect_client_credentials"},
            "incorrect_client_credentials",
            False,
        ),
        ({"error": "unauthorized_client"}, "unauthorized_client", False),
        # Anything unknown is "other" and deletes nothing.
        ({"error": "something_new"}, "other", False),
        ({"error": "BAD_REFRESH_TOKEN"}, "other", False),
        ({"error": 42}, "other", False),
        ({"error": None}, "other", False),
        # An answer with both is still an error.
        ({**token_answer(), "error": "bad_refresh_token"}, "bad_refresh_token", True),
    ],
)
async def test_refusal_arrives_as_http_200_and_only_one_name_means_dead(
    oauth: GitHubOAuthClient,
    http_mock: respx.MockRouter,
    answer: dict[str, Any],
    reason: str,
    dead: bool,
) -> None:
    http_mock.post(ACCESS_TOKEN_URL).mock(return_value=httpx.Response(200, json=answer))

    with pytest.raises(TokenRefreshRefusedError) as caught:
        await _refresh(oauth)

    assert (caught.value.reason, caught.value.token_is_dead) == (reason, dead)
    # GitHub's free text and our secrets stay out of the error.
    text = _everything_about(caught.value)
    assert "incorrect or expired" not in text
    for value in LEAK_VALUES:
        assert value not in text


@pytest.mark.parametrize(
    "answer",
    [
        [],
        "text",
        {},
        {"access_token": "", "token_type": "bearer"},
        {"access_token": "x", "token_type": "mac"},
        {"access_token": "x", "token_type": "bearer", "expires_in": 0},
        {"access_token": "x", "token_type": "bearer", "expires_in": "soon"},
    ],
)
async def test_unusable_refresh_answer_is_not_a_token(
    oauth: GitHubOAuthClient, http_mock: respx.MockRouter, answer: Any
) -> None:
    http_mock.post(ACCESS_TOKEN_URL).mock(return_value=httpx.Response(200, json=answer))

    with pytest.raises(GitHubUnavailableError, match="unexpected answer") as caught:
        await _refresh(oauth)

    assert caught.value.__context__ is None


async def test_refresh_failure_keeps_no_link_to_the_request(
    oauth: GitHubOAuthClient, http_mock: respx.MockRouter
) -> None:
    http_mock.post(ACCESS_TOKEN_URL).mock(
        side_effect=httpx.ConnectError(f"refused {DUMMY_REFRESH}")
    )

    with pytest.raises(GitHubUnavailableError, match="network error") as caught:
        await _refresh(oauth)

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    text = _everything_about(caught.value)
    for value in LEAK_VALUES:
        assert value not in text


async def test_rate_limited_refresh_reports_its_waiting_time(
    oauth: GitHubOAuthClient, http_mock: respx.MockRouter
) -> None:
    http_mock.post(ACCESS_TOKEN_URL).mock(
        return_value=httpx.Response(429, json={}, headers={"retry-after": "45"})
    )

    with pytest.raises(GitHubUnavailableError, match="rate limited") as caught:
        await _refresh(oauth)

    assert caught.value.retry_after_seconds == 45


# --- One repository: "does this user administer it, right now?" -----------------------


def _many(count: int, *, admin_of: int | None = None) -> list[dict[str, Any]]:
    """``count`` repositories with the ids 1..count, all readable; one of
    them administered."""
    return [
        _repository(number, "admin" if number == admin_of else "read")
        for number in range(1, count + 1)
    ]


async def test_one_repository_is_found_with_the_users_permissions(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    route = _pages(http_mock, REPOSITORIES, "repositories", _many(3, admin_of=2))

    found = await client.find_installation_repository(TOKEN, 4242, 2, _budget())

    assert found == UserRepository(
        id=2, permissions=RepositoryPermissions(**flags_for("admin"))
    )
    assert found is not None and found.permission() == "admin"
    # The user's own token, to exactly this installation's listing.
    request = route.calls.last.request
    assert request.headers["authorization"] == f"Bearer {DUMMY_ACCESS}"
    assert request.url.path == "/user/installations/4242/repositories"
    assert dict(request.url.params) == {"per_page": str(PER_PAGE), "page": "1"}


async def test_the_listing_is_read_only_as_far_as_the_repository(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    items = _many(3 * PER_PAGE, admin_of=PER_PAGE + 7)
    route = _pages(http_mock, REPOSITORIES, "repositories", items)
    budget = _budget()

    found = await client.find_installation_repository(TOKEN, 4242, PER_PAGE + 7, budget)

    assert found is not None and found.permission() == "admin"
    # Page two holds it. Page three is never asked for.
    assert route.call_count == 2
    assert budget.used == 2


@pytest.mark.parametrize(
    ("count", "requests"), [(0, 1), (3, 1), (PER_PAGE, 1), (2 * PER_PAGE + 5, 3)]
)
async def test_not_there_is_said_only_after_the_whole_listing(
    client: GitHubUserClient, http_mock: respx.MockRouter, count: int, requests: int
) -> None:
    route = _pages(http_mock, REPOSITORIES, "repositories", _many(count))

    found = await client.find_installation_repository(TOKEN, 4242, 999_999, _budget())

    assert found is None
    assert route.call_count == requests


async def test_an_incomplete_listing_is_never_taken_for_a_no(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    # GitHub announces 5 and delivers 3. The repository may be among the
    # two that are missing: this is "could not answer", not "not there".
    _pages(http_mock, REPOSITORIES, "repositories", _many(3), total=5)

    with pytest.raises(GitHubUnavailableError) as caught:
        await client.find_installation_repository(TOKEN, 4242, 999_999, _budget())

    assert caught.value.reason == "incomplete listing"


async def test_a_later_page_that_fails_is_not_a_no_either(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    items = _many(2 * PER_PAGE)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.params["page"] == "2":
            return httpx.Response(502)
        return httpx.Response(
            200, json={"total_count": len(items), "repositories": items[:PER_PAGE]}
        )

    http_mock.get(REPOSITORIES).mock(side_effect=answer)

    with pytest.raises(GitHubUnavailableError):
        await client.find_installation_repository(TOKEN, 4242, PER_PAGE + 1, _budget())


async def test_a_question_that_needs_too_many_requests_is_not_asked_to_the_end(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    route = _pages(
        http_mock, REPOSITORIES, "repositories", _many(3 * PER_PAGE, admin_of=250)
    )

    with pytest.raises(ListingTooLargeError):
        await client.find_installation_repository(TOKEN, 4242, 250, _budget(2))

    # Two requests were allowed and made; the page that holds it was not.
    assert route.call_count == 2


@pytest.mark.parametrize(
    ("permission", "expected"),
    [
        ("maintain", "maintain"),
        ("write", "write"),
        ("triage", "triage"),
        ("read", "read"),
        (None, None),
    ],
)
async def test_a_repository_that_is_listed_without_admin_is_not_administered(
    client: GitHubUserClient,
    http_mock: respx.MockRouter,
    permission: str | None,
    expected: str | None,
) -> None:
    _pages(http_mock, REPOSITORIES, "repositories", [_repository(7, permission)])

    found = await client.find_installation_repository(TOKEN, 4242, 7, _budget())

    assert found is not None
    assert found.permission() == expected
    assert found.permission() != "admin"


@pytest.mark.parametrize("flag", ["true", 1, "yes", None])
async def test_an_admin_flag_that_is_not_a_real_true_proves_nothing(
    client: GitHubUserClient, http_mock: respx.MockRouter, flag: Any
) -> None:
    item = _repository(7, "read")
    item["permissions"]["admin"] = flag
    _pages(http_mock, REPOSITORIES, "repositories", [item])

    # The answer cannot be read as it stands: no yes, and no "no" either.
    with pytest.raises(GitHubUnavailableError) as caught:
        await client.find_installation_repository(TOKEN, 4242, 7, _budget())

    assert caught.value.reason == "unexpected answer"


async def test_the_question_gets_the_same_errors_as_the_listing(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    answers: list[tuple[httpx.Response, type[GitHubAppError]]] = [
        (httpx.Response(401, json={}), UserTokenRejectedError),
        (httpx.Response(403, json={}), UserRequestRefusedError),
        (httpx.Response(404, json={}), UserRequestRefusedError),
        (httpx.Response(429, json={}), GitHubUnavailableError),
        (httpx.Response(500), GitHubUnavailableError),
        (httpx.Response(200, text="<html>"), GitHubUnavailableError),
        (
            httpx.Response(302, headers={"location": "https://example.invalid/"}),
            GitHubUnavailableError,
        ),
    ]
    for answer, expected in answers:
        route = http_mock.get(REPOSITORIES).mock(return_value=answer)
        asked_before = route.call_count

        with pytest.raises(expected) as caught:
            await client.find_installation_repository(TOKEN, 4242, 7, _budget())

        # Exactly that class: a refusal is never an outage or vice versa.
        assert type(caught.value) is expected, answer.status_code
        # Asked once: no retry, and no redirect followed.
        assert route.call_count == asked_before + 1
        assert DUMMY_ACCESS not in _everything_about(caught.value)
        assert caught.value.__context__ is None


async def test_a_rate_limited_question_says_how_long_to_wait(
    client: GitHubUserClient, http_mock: respx.MockRouter
) -> None:
    http_mock.get(REPOSITORIES).mock(
        return_value=httpx.Response(429, json={}, headers={"retry-after": "77"})
    )

    with pytest.raises(GitHubUnavailableError) as caught:
        await client.find_installation_repository(TOKEN, 4242, 7, _budget())

    assert (caught.value.reason, caught.value.retry_after_seconds) == (
        "rate limited",
        77,
    )
