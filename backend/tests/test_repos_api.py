"""``/api/v1/repos`` over HTTP: what each signed-in user gets to see."""

import io
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.api.routes import repos as repo_routes
from app.core.config import Settings
from app.core.logging import configure_logging
from app.main import create_app
from support.accounts import SessionFactory
from support.authz import (
    NO_SUCH_ID,
    Api,
    TwoTenants,
    build_api,
    two_tenants,
    without_request_id,
)
from support.installations import REPO_A, REPO_B, REPO_C, REPO_NAME_MARKER
from support.oauth import CLIENT_ID, DUMMY_CLIENT_SECRET

SettingsFactory = Callable[..., Settings]

REPOS = "/api/v1/repos"
NOT_FOUND = {"error": {"code": "not_found", "message": "Resource not found."}}


@pytest.fixture
async def t(session_factory: SessionFactory) -> TwoTenants:
    return await two_tenants(session_factory)


@pytest.fixture
def api(make_settings: SettingsFactory, t: TwoTenants) -> Api:
    return build_api(create_app(make_settings()), t.world)


# --- Listing ------------------------------------------------------------------


async def test_list_is_the_users_own_repositories(api: Api, t: TwoTenants) -> None:
    async with api.browser(t.alice) as browser:
        response = await browser.get(REPOS)

    assert response.status_code == 200
    # The whole answer, key by key: nothing else may ever appear in it.
    assert response.json() == {
        "repositories": [
            {
                "id": t.repo_a,
                "github_repository_id": REPO_A,
                "full_name": f"{REPO_NAME_MARKER}/{REPO_A}",
                "private": True,
                "permission": "admin",
                "reviews_enabled": False,
            },
            {
                "id": t.repo_b,
                "github_repository_id": REPO_B,
                "full_name": f"{REPO_NAME_MARKER}/{REPO_B}",
                "private": True,
                "permission": "read",
                "reviews_enabled": False,
            },
        ],
        "next_after": None,
        "access_synced_at": "2026-12-23T12:00:00Z",
        "access_is_fresh": True,
    }


async def test_two_users_get_two_different_lists(api: Api, t: TwoTenants) -> None:
    async with api.browser(t.alice) as alice, api.browser(t.bob) as bob:
        hers = (await alice.get(REPOS)).json()
        his = (await bob.get(REPOS)).json()

    assert [r["id"] for r in hers["repositories"]] == [t.repo_a, t.repo_b]
    assert [r["id"] for r in his["repositories"]] == [t.repo_c]
    assert str(REPO_C) not in json.dumps(hers)
    assert str(REPO_A) not in json.dumps(his)
    assert str(REPO_B) not in json.dumps(his)


async def test_list_says_when_access_is_too_old_to_show_anything(
    api: Api, t: TwoTenants
) -> None:
    t.world.clock.advance(hours=1)

    async with api.browser(t.alice) as browser:
        body = (await browser.get(REPOS)).json()

    assert body["repositories"] == []
    assert body["access_is_fresh"] is False
    assert body["access_synced_at"] == "2026-12-23T12:00:00Z"


async def test_list_in_pages(api: Api, t: TwoTenants) -> None:
    async with api.browser(t.alice) as browser:
        first = (await browser.get(REPOS, params={"limit": 1})).json()
        second = (
            await browser.get(REPOS, params={"limit": 1, "after": first["next_after"]})
        ).json()

    assert [r["id"] for r in first["repositories"]] == [t.repo_a]
    assert first["next_after"] == t.repo_a
    assert [r["id"] for r in second["repositories"]] == [t.repo_b]
    assert second["next_after"] is None


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 101},
        {"limit": -5},
        {"limit": "many"},
        {"after": 0},
        {"after": -1},
        {"after": "x"},
        {"after": 2**63},
    ],
)
async def test_list_refuses_paging_values_out_of_range(
    api: Api, t: TwoTenants, params: dict[str, Any]
) -> None:
    async with api.browser(t.alice) as browser:
        response = await browser.get(REPOS, params=params)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_nobody_can_ask_for_another_users_list(api: Api, t: TwoTenants) -> None:
    # There is no parameter that selects a user; extra ones are ignored.
    async with api.browser(t.bob) as browser:
        response = await browser.get(
            REPOS,
            params={
                "user_id": t.alice.user_id,
                "github_user_id": t.alice.github_user_id,
                "login": t.alice.login,
                "as": "admin",
            },
            headers={"X-User-Id": str(t.alice.user_id), "X-Admin": "true"},
        )

    assert [r["id"] for r in response.json()["repositories"]] == [t.repo_c]


# --- One repository -----------------------------------------------------------


async def test_user_reads_their_own_repository(api: Api, t: TwoTenants) -> None:
    async with api.browser(t.alice) as browser:
        response = await browser.get(f"{REPOS}/{t.repo_b}")

    assert response.status_code == 200
    assert response.json() == {
        "id": t.repo_b,
        "github_repository_id": REPO_B,
        "full_name": f"{REPO_NAME_MARKER}/{REPO_B}",
        "private": True,
        "permission": "read",
        "reviews_enabled": False,
    }


async def test_someone_elses_repository_looks_exactly_like_none(
    api: Api, t: TwoTenants
) -> None:
    async with api.browser(t.bob) as browser:
        foreign = await browser.get(f"{REPOS}/{t.repo_a}")
        missing = await browser.get(f"{REPOS}/{NO_SUCH_ID}")
        t.world.clock.advance(hours=1)
        stale = await browser.get(f"{REPOS}/{t.repo_c}")

    for response in (foreign, missing, stale):
        assert response.status_code == 404
        assert without_request_id(response.json()) == NOT_FOUND
        # Not a byte of the repository in the refusal.
        assert REPO_NAME_MARKER not in response.text
    assert foreign.headers.keys() == missing.headers.keys() == stale.headers.keys()
    assert len(foreign.content) == len(missing.content) == len(stale.content)


async def test_the_id_is_ours_not_githubs(api: Api, t: TwoTenants) -> None:
    # 701 is GitHub's id of Alice's repository. It is not an address here.
    async with api.browser(t.alice) as browser:
        response = await browser.get(f"{REPOS}/{REPO_A}")

    assert response.status_code == 404


@pytest.mark.parametrize(
    "repo_id", ["abc", "1.5", "0", "-1", str(2**63), "1e3", "0x10", "%20", "1%2F2"]
)
async def test_something_that_is_not_an_id_is_refused_before_any_query(
    api: Api, t: TwoTenants, repo_id: str
) -> None:
    async with api.browser(t.alice) as browser:
        response = await browser.get(f"{REPOS}/{repo_id}")

    assert response.status_code in {404, 422}
    assert response.status_code != 200
    if response.status_code == 422:
        assert response.json()["error"]["code"] == "validation_error"


async def test_the_largest_possible_id_is_simply_not_found(
    api: Api, t: TwoTenants
) -> None:
    async with api.browser(t.alice) as browser:
        response = await browser.get(f"{REPOS}/{2**63 - 1}")

    assert response.status_code == 404


# --- Who may ask at all ---------------------------------------------------------


@pytest.mark.parametrize("path", [REPOS, f"{REPOS}/1"])
async def test_without_a_session_the_answer_is_401(
    api: Api, t: TwoTenants, path: str
) -> None:
    async with api.browser() as browser:
        response = await browser.get(path)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
    assert REPO_NAME_MARKER not in response.text


async def test_an_unknown_cookie_is_401(api: Api, t: TwoTenants) -> None:
    async with api.browser() as browser:
        browser.cookies.set("codesage_session", "not-a-session")
        response = await browser.get(REPOS)

    assert response.status_code == 401


async def test_answers_are_never_stored(api: Api, t: TwoTenants) -> None:
    async with api.browser(t.alice) as browser:
        answers = [await browser.get(REPOS), await browser.get(f"{REPOS}/{t.repo_a}")]

    assert [r.status_code for r in answers] == [200, 200]
    assert [r.headers["cache-control"] for r in answers] == ["no-store", "no-store"]


async def test_refusals_are_never_stored_either(api: Api, t: TwoTenants) -> None:
    # The 404 for a repository can be a 200 after the next access sync. A
    # browser that kept the 404 would go on showing it.
    async with api.browser(t.bob) as bob, api.browser() as nobody:
        answers = [
            await bob.get(f"{REPOS}/{t.repo_a}"),
            await bob.get(f"{REPOS}/abc"),
            await nobody.get(REPOS),
            await bob.post(REPOS),
        ]

    assert [r.status_code for r in answers] == [404, 422, 401, 405]
    assert {r.headers["cache-control"] for r in answers} == {"no-store"}


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_the_routes_only_read(api: Api, t: TwoTenants, method: str) -> None:
    async with api.browser(t.alice) as browser:
        listing = await browser.request(method, REPOS, headers=api.csrf(t.alice))
        one = await browser.request(
            method, f"{REPOS}/{t.repo_a}", headers=api.csrf(t.alice)
        )

    assert listing.status_code == 405
    assert one.status_code == 405


async def test_the_routes_do_not_exist_where_nobody_can_sign_in(
    make_settings: SettingsFactory, app_key_file: Path, t: TwoTenants
) -> None:
    app: FastAPI = create_app(
        make_settings(
            app_env="production",
            github_app_client_id=CLIENT_ID,
            github_app_private_key_path=app_key_file,
            github_app_client_secret=DUMMY_CLIENT_SECRET,
            github_webhook_secret="w" * 32,
            app_base_url="https://codesage.example",
            token_encryption_keys=_dummy_key(),
        )
    )
    api = build_api(app, t.world)

    async with api.browser(t.alice) as browser:
        answers = [await browser.get(REPOS), await browser.get(f"{REPOS}/{t.repo_a}")]

    # Local-only until rate limiting exists (Phase 4.5), like /me.
    assert [r.status_code for r in answers] == [404, 404]
    # The session was not even looked up.
    assert api.sessions.asked == []


def _dummy_key() -> str:
    from support.keys import DUMMY_KEY

    return DUMMY_KEY


async def test_the_database_being_down_is_503_not_an_empty_list(
    api: Api, t: TwoTenants, monkeypatch: pytest.MonkeyPatch
) -> None:
    # (The session stand-in answers from memory; this is about the list.)
    from sqlalchemy.exc import OperationalError

    from app.repositories import tenant

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise OperationalError("SELECT", {}, Exception("host=db password=x"))

    monkeypatch.setattr(tenant, "list_repositories", broken)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.app, raise_app_exceptions=False),
        base_url="http://127.0.0.1:5174",
        cookies=dict((await _cookies(api, t)).items()),
    ) as browser:
        response = await browser.get(REPOS)

    # Never "you have no repositories": the caller is told it failed.
    assert response.status_code >= 500
    assert "password" not in response.text
    assert "repositories" not in response.text


async def _cookies(api: Api, t: TwoTenants) -> httpx.Cookies:
    async with api.browser(t.alice) as browser:
        return browser.cookies


# --- What the answers are made of ------------------------------------------------


def test_answers_have_exactly_these_fields() -> None:
    assert set(repo_routes.RepositoryItem.model_fields) == {
        "id",
        "github_repository_id",
        "full_name",
        "private",
        "permission",
        "reviews_enabled",
    }
    assert set(repo_routes.RepositoryList.model_fields) == {
        "repositories",
        "next_after",
        "access_synced_at",
        "access_is_fresh",
    }


async def test_requests_log_ids_and_never_a_repository_name(
    api: Api, t: TwoTenants
) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    async with api.browser(t.alice) as browser:
        await browser.get(REPOS)
        await browser.get(f"{REPOS}/{t.repo_a}")
        await browser.get(f"{REPOS}/{t.repo_c}")

    logged = buffer.getvalue()
    assert REPO_NAME_MARKER not in logged
    assert "alice-login-marker" not in logged
    events = [json.loads(line)["event"] for line in logged.splitlines()]
    assert events.count("repo_access_denied") == 1
