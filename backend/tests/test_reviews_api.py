"""``PUT /api/v1/repos/{repo_id}/reviews`` through the real application.

The real routes, the real session and CSRF checks, the real service, the
real live check and PostgreSQL. Only GitHub is a stand-in.

The world of ``support.authz.two_tenants``:

    installation 4242: repositories 701, 702     installation 5151: 703
    ALICE: 701 admin, 702 read                   BOB: 703 write
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.api.routes.consent import ReviewsRequest
from app.core.config import Settings
from app.github.errors import (
    GitHubAppError,
    GitHubUnavailableError,
    ListingTooLargeError,
)
from app.main import create_app
from app.models import AuditLog, Repository
from app.services.sessions import SignedInUser
from support.access import StubGitHub
from support.accounts import SessionFactory
from support.authz import (
    ALICE_LOGIN,
    BOB_LOGIN,
    CSRF,
    NO_SUCH_ID,
    Api,
    TwoTenants,
    build_api,
    two_tenants,
    without_request_id,
)
from support.consent import ACCEPT_V1
from support.installations import INSTALLATION_ID
from support.keys import DUMMY_KEY
from support.oauth import CLIENT_ID, DUMMY_CLIENT_SECRET

SettingsFactory = Callable[..., Settings]

NOT_FOUND = {"error": {"code": "not_found", "message": "Resource not found."}}
ON, OFF = {"enabled": True}, {"enabled": False}


def _url(repository_id: int) -> str:
    return f"/api/v1/repos/{repository_id}/reviews"


def _consent(repository_id: int) -> str:
    return f"/api/v1/repos/{repository_id}/consent"


@pytest.fixture
async def t(session_factory: SessionFactory) -> TwoTenants:
    return await two_tenants(session_factory)


@pytest.fixture
def api(make_settings: SettingsFactory, t: TwoTenants) -> Api:
    return build_api(create_app(make_settings()), t.world)


def _github(t: TwoTenants, user: SignedInUser | None = None) -> StubGitHub:
    return t.world.github[(user or t.alice).user_id]


def _questions(t: TwoTenants) -> int:
    return sum(stub.finds for stub in t.world.github.values())


def _down(t: TwoTenants, error: GitHubAppError) -> None:
    """From now on GitHub fails every admin question about Alice."""
    github = _github(t)

    async def failing(*args: Any, **kwargs: Any) -> Any:
        github.finds += 1
        raise error

    github.find_installation_repository = failing  # type: ignore[method-assign]


async def _switches(t: TwoTenants) -> dict[int, bool]:
    """The stored switch of every repository."""
    async with t.world.factory() as session:
        found = await session.execute(select(Repository.id, Repository.reviews_enabled))
        return {int(row.id): bool(row.reviews_enabled) for row in found}


async def _audit(t: TwoTenants) -> list[AuditLog]:
    async with t.world.factory() as session:
        found = await session.execute(select(AuditLog).order_by(AuditLog.id))
        return list(found.scalars())


async def _consented(api: Api, t: TwoTenants, browser: httpx.AsyncClient) -> None:
    given = await browser.post(
        _consent(t.repo_a), json=ACCEPT_V1, headers=api.csrf(t.alice)
    )
    assert given.status_code == 200


# --- The request -----------------------------------------------------------------


async def test_an_administrator_switches_the_reviews_on_and_off(
    api: Api, t: TwoTenants
) -> None:
    url = _url(t.repo_a)
    async with api.browser(t.alice) as browser:
        await _consented(api, t, browser)
        state = (await browser.get(_consent(t.repo_a))).json()
        on = await browser.put(url, json=ON, headers=api.csrf(t.alice))
        seen = await browser.get(_consent(t.repo_a))
        listed = await browser.get("/api/v1/repos")
        one = await browser.get(f"/api/v1/repos/{t.repo_a}")
        off = await browser.put(url, json=OFF, headers=api.csrf(t.alice))
        after = await browser.get("/api/v1/repos")

    assert state["reviews_enabled"] is False
    assert [r.status_code for r in (on, seen, listed, one, off, after)] == [200] * 6
    # The answer is the whole state, the same object the consent route gives.
    assert on.json() == {**state, "reviews_enabled": True}
    assert seen.json() == on.json()
    assert off.json() == state
    # And the lists say the same.
    assert {r["id"]: r["reviews_enabled"] for r in listed.json()["repositories"]} == {
        t.repo_a: True,
        t.repo_b: False,
    }
    assert one.json()["reviews_enabled"] is True
    assert {r["reviews_enabled"] for r in after.json()["repositories"]} == {False}
    assert await _switches(t) == {t.repo_a: False, t.repo_b: False, t.repo_c: False}
    assert await _audit(t) == []


async def test_without_consent_the_answer_is_409_and_says_what_to_do(
    api: Api, t: TwoTenants
) -> None:
    async with api.browser(t.alice) as browser:
        response = await browser.put(_url(t.repo_a), json=ON, headers=api.csrf(t.alice))
        # Off is always possible, with or without a consent.
        off = await browser.put(_url(t.repo_a), json=OFF, headers=api.csrf(t.alice))

    assert response.status_code == 409
    assert without_request_id(response.json()) == {
        "error": {
            "code": "consent_required",
            "message": (
                "This repository has no consent for the current consent text. "
                "Accept the text first."
            ),
        }
    }
    assert response.headers["cache-control"] == "no-store"
    assert (off.status_code, off.json()["reviews_enabled"]) == (200, False)
    assert _questions(t) == 0
    assert set((await _switches(t)).values()) == {False}


async def test_withdrawing_the_consent_is_seen_in_every_answer_at_once(
    api: Api, t: TwoTenants
) -> None:
    async with api.browser(t.alice) as browser:
        await _consented(api, t, browser)
        await browser.put(_url(t.repo_a), json=ON, headers=api.csrf(t.alice))
        withdrawn = await browser.delete(_consent(t.repo_a), headers=api.csrf(t.alice))
        listed = await browser.get("/api/v1/repos")
        t.world.clock.advance(seconds=1)
        again = await browser.post(
            _consent(t.repo_a), json=ACCEPT_V1, headers=api.csrf(t.alice)
        )
        still = await browser.get(f"/api/v1/repos/{t.repo_a}")

    assert (withdrawn.json()["active"], withdrawn.json()["reviews_enabled"]) == (
        False,
        False,
    )
    assert {r["reviews_enabled"] for r in listed.json()["repositories"]} == {False}
    # A new consent, and the reviews stay off.
    assert (again.json()["active"], again.json()["reviews_enabled"]) == (True, False)
    assert still.json()["reviews_enabled"] is False
    assert set((await _switches(t)).values()) == {False}


async def test_no_answer_is_stored_by_a_browser(api: Api, t: TwoTenants) -> None:
    async with api.browser(t.alice) as browser, api.browser(t.bob) as stranger:
        await _consented(api, t, browser)
        answers = [
            await browser.put(_url(t.repo_a), json=ON, headers=api.csrf(t.alice)),
            await browser.put(_url(t.repo_a), json=OFF, headers=api.csrf(t.alice)),
            await browser.put(_url(t.repo_b), json=ON, headers=api.csrf(t.alice)),
            await stranger.put(_url(t.repo_a), json=ON, headers=api.csrf(t.bob)),
            await browser.put(_url(t.repo_a), json={}, headers=api.csrf(t.alice)),
            await browser.put(_url(t.repo_a), json=ON),
        ]

    assert [r.status_code for r in answers] == [200, 200, 404, 404, 422, 403]
    assert {r.headers.get("cache-control") for r in answers} == {"no-store"}


async def test_the_answers_hold_no_name_no_token_and_nobody_else(
    api: Api, t: TwoTenants
) -> None:
    async with api.browser(t.alice) as browser:
        await _consented(api, t, browser)
        answers = [
            await browser.put(_url(t.repo_a), json=ON, headers=api.csrf(t.alice)),
            await browser.put(_url(t.repo_a), json=OFF, headers=api.csrf(t.alice)),
        ]

    for answer in answers:
        shown = answer.text + repr(sorted(answer.headers.items()))
        for secret in (
            ALICE_LOGIN,
            BOB_LOGIN,
            "dummy-test-only",
            api.csrf(t.alice)[CSRF],
            str(INSTALLATION_ID),
            "user_id",
            "reviews_disabled_at",
        ):
            assert secret not in shown, secret
        assert set(answer.json()) == {
            "repository_id",
            "active",
            "current_text_version",
            "granted_at",
            "granted_by_you",
            "reviews_enabled",
            "can_change",
        }


# --- Who ---------------------------------------------------------------------------


async def test_without_a_session_the_answer_is_401(api: Api, t: TwoTenants) -> None:
    async with api.browser() as nobody:
        answers = [
            await nobody.put(_url(t.repo_a), json=ON),
            await nobody.put(_url(t.repo_a), json=OFF),
            await nobody.put(_url(NO_SUCH_ID), json=ON),
        ]

    assert [r.status_code for r in answers] == [401, 401, 401]
    assert {r.json()["error"]["code"] for r in answers} == {"unauthorized"}
    assert _questions(t) == 0


async def test_who_is_no_administrator_is_told_the_repository_does_not_exist(
    api: Api, t: TwoTenants
) -> None:
    async with api.browser(t.alice) as browser, api.browser(t.bob) as stranger:
        await _consented(api, t, browser)
        await browser.put(_url(t.repo_a), json=ON, headers=api.csrf(t.alice))
        asked = _questions(t)
        answers = [
            # A reader, a writer, another tenant, and no repository at all:
            # on and off, each the same answer.
            await call(url, json=body, headers=api.csrf(user))
            for call, user, url in (
                (browser.put, t.alice, _url(t.repo_b)),
                (stranger.put, t.bob, _url(t.repo_c)),
                (stranger.put, t.bob, _url(t.repo_a)),
                (browser.put, t.alice, _url(t.repo_c)),
                (browser.put, t.alice, _url(NO_SUCH_ID)),
            )
            for body in (ON, OFF)
        ]

    assert [r.status_code for r in answers] == [404] * 10
    assert {repr(without_request_id(r.json())) for r in answers} == {repr(NOT_FOUND)}
    assert _questions(t) == asked
    assert await _switches(t) == {t.repo_a: True, t.repo_b: False, t.repo_c: False}


async def test_githubs_no_is_told_as_not_found(api: Api, t: TwoTenants) -> None:
    async with api.browser(t.alice) as browser:
        await _consented(api, t, browser)
        _github(t).grant(INSTALLATION_ID, r701="maintain")
        response = await browser.put(_url(t.repo_a), json=ON, headers=api.csrf(t.alice))

    assert response.status_code == 404
    assert without_request_id(response.json()) == NOT_FOUND
    assert set((await _switches(t)).values()) == {False}


# --- CSRF --------------------------------------------------------------------------


@pytest.mark.parametrize("body", [ON, OFF], ids=["on", "off"])
async def test_a_switch_without_the_csrf_header_is_refused_and_changes_nothing(
    api: Api, t: TwoTenants, body: dict[str, bool]
) -> None:
    url = _url(t.repo_a)
    async with api.browser(t.alice) as browser:
        await _consented(api, t, browser)
        if body is OFF:
            await browser.put(url, json=ON, headers=api.csrf(t.alice))
        before = await _switches(t)
        asked = _questions(t)
        async with api.browser(t.bob):
            pass  # (Bob's browser exists, so his token below is a real one.)
        answers = [
            await browser.put(url, json=body),
            await browser.put(url, json=body, headers={CSRF: ""}),
            await browser.put(url, json=body, headers={CSRF: "x" * 43}),
            await browser.put(url, json=body, headers=api.csrf(t.bob)),
        ]

    assert [r.status_code for r in answers] == [403, 403, 403, 403]
    assert {r.json()["error"]["code"] for r in answers} == {"csrf_failed"}
    assert _questions(t) == asked
    assert await _switches(t) == before


# --- The body ------------------------------------------------------------------------

_NOT_A_SWITCH: list[Any] = [
    {},
    {"enabled": 1},
    {"enabled": 0},
    {"enabled": "true"},
    {"enabled": "on"},
    {"enabled": None},
    {"enabled": [True]},
    {"enabled": True, "repository_id": 1},
    {"enabled": True, "reviews_enabled": True},
    {"enabled": False, "force": True},
    {"reviews_enabled": True},
    {"Enabled": True},
    [True],
    True,
    "true",
    None,
]


@pytest.mark.parametrize("body", _NOT_A_SWITCH, ids=repr)
async def test_a_body_that_is_not_exactly_a_switch_is_refused(
    api: Api, t: TwoTenants, body: Any
) -> None:
    async with api.browser(t.alice) as browser:
        await _consented(api, t, browser)
        asked = _questions(t)
        response = await browser.put(
            _url(t.repo_a), json=body, headers=api.csrf(t.alice)
        )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert _questions(t) == asked
    assert set((await _switches(t)).values()) == {False}


async def test_a_refused_body_is_not_repeated_in_the_answer(
    api: Api, t: TwoTenants
) -> None:
    marker = "what-the-client-sent-marker"
    async with api.browser(t.alice) as browser:
        answers = [
            await browser.put(
                _url(t.repo_a), json={"enabled": marker}, headers=api.csrf(t.alice)
            ),
            await browser.put(
                _url(t.repo_a),
                json={"enabled": True, marker: marker},
                headers=api.csrf(t.alice),
            ),
            await browser.put(
                _url(t.repo_a),
                content=f"{{{marker}".encode(),
                headers={**api.csrf(t.alice), "Content-Type": "application/json"},
            ),
        ]

    assert [r.status_code for r in answers] == [422, 422, 422]
    # (The second answer names the field that is not allowed: a name the
    # caller chose. Its VALUE is never repeated.)
    assert marker not in answers[0].text
    assert marker not in answers[2].text
    assert f'"{marker}"' not in answers[1].text.replace(f'"body.{marker}"', "")


def test_only_the_json_values_true_and_false_are_a_switch() -> None:
    """In Python ``1 == True`` and ``0 == False``. The model asks for the
    value itself, so "enabled": 1 switches nothing on."""
    assert ReviewsRequest.model_validate_json('{"enabled": true}').enabled is True
    assert ReviewsRequest.model_validate_json('{"enabled": false}').enabled is False
    for value in ("1", "0", "1.0", '"true"', '"false"', "null", "[true]", "{}"):
        with pytest.raises(ValidationError) as caught:
            ReviewsRequest.model_validate_json(f'{{"enabled": {value}}}')
        # The refusal does not repeat what was sent.
        assert "input_value" not in str(caught.value)
    with pytest.raises(ValidationError):
        ReviewsRequest.model_validate_json('{"enabled": true, "more": 1}')
    with pytest.raises(ValidationError):
        ReviewsRequest.model_validate_json("{}")


@pytest.mark.parametrize("repo_id", ["0", "-1", "abc", "1.5", str(2**63), "701x"])
async def test_an_id_that_cannot_be_one_is_refused(
    api: Api, t: TwoTenants, repo_id: str
) -> None:
    async with api.browser(t.alice) as browser:
        response = await browser.put(
            f"/api/v1/repos/{repo_id}/reviews", json=ON, headers=api.csrf(t.alice)
        )

    assert response.status_code == 422
    assert _questions(t) == 0


@pytest.mark.parametrize("method", ["GET", "POST", "PATCH", "DELETE"])
async def test_there_is_no_other_way_to_move_the_switch(
    api: Api, t: TwoTenants, method: str
) -> None:
    async with api.browser(t.alice) as browser:
        await _consented(api, t, browser)
        response = await browser.request(
            method, _url(t.repo_a), json=ON, headers=api.csrf(t.alice)
        )

    assert response.status_code == 405
    assert set((await _switches(t)).values()) == {False}


# --- When GitHub cannot confirm ----------------------------------------------------


@pytest.mark.parametrize(
    ("error", "retry_after"),
    [
        (GitHubUnavailableError("timeout"), None),
        (GitHubUnavailableError("rate limited", retry_after_seconds=77), "77"),
        (GitHubUnavailableError("rate limited", retry_after_seconds=10**9), "3600"),
        (ListingTooLargeError(), None),
    ],
    ids=["outage", "rate limit", "rate limit huge", "listing too large"],
)
async def test_switching_on_while_github_cannot_confirm_is_503(
    api: Api, t: TwoTenants, error: GitHubAppError, retry_after: str | None
) -> None:
    async with api.browser(t.alice) as browser:
        await _consented(api, t, browser)
        _down(t, error)
        response = await browser.put(_url(t.repo_a), json=ON, headers=api.csrf(t.alice))

    assert response.status_code == 503
    assert without_request_id(response.json()) == {
        "error": {
            "code": "service_unavailable",
            "message": (
                "GitHub could not confirm your permission right now. Try again later."
            ),
        }
    }
    assert response.headers.get("retry-after") == retry_after
    assert response.headers["cache-control"] == "no-store"
    assert set((await _switches(t)).values()) == {False}
    # No exception was made, so there is nothing to record.
    assert await _audit(t) == []


async def test_switching_off_during_an_outage_works(api: Api, t: TwoTenants) -> None:
    async with api.browser(t.alice) as browser:
        await _consented(api, t, browser)
        await browser.put(_url(t.repo_a), json=ON, headers=api.csrf(t.alice))
        _down(t, GitHubUnavailableError("timeout"))
        asked = _questions(t)
        response = await browser.put(
            _url(t.repo_a), json=OFF, headers=api.csrf(t.alice)
        )

    assert (response.status_code, response.json()["reviews_enabled"]) == (200, False)
    assert _questions(t) == asked
    assert set((await _switches(t)).values()) == {False}
    assert await _audit(t) == []


async def test_a_request_under_way_when_the_reviews_were_switched_off_is_a_conflict(
    api: Api, t: TwoTenants
) -> None:
    url = _url(t.repo_a)
    async with api.browser(t.alice) as browser:
        await _consented(api, t, browser)

        async def switched_off_meanwhile() -> None:
            t.world.clock.advance(seconds=1)
            done = await browser.put(url, json=OFF, headers=api.csrf(t.alice))
            assert done.status_code == 200
            t.world.clock.advance(seconds=1)

        _github(t).during_find = switched_off_meanwhile
        response = await browser.put(url, json=ON, headers=api.csrf(t.alice))

    assert response.status_code == 409
    assert without_request_id(response.json()) == {
        "error": {
            "code": "conflict",
            "message": (
                "The repository changed while GitHub was being asked. Try again."
            ),
        }
    }
    assert set((await _switches(t)).values()) == {False}


# --- Where the route exists --------------------------------------------------------


async def test_the_route_does_not_exist_where_nobody_can_sign_in(
    make_settings: SettingsFactory, t: TwoTenants, app_key_file: Path
) -> None:
    app = create_app(
        make_settings(
            app_env="production",
            github_app_client_id=CLIENT_ID,
            github_app_private_key_path=app_key_file,
            github_app_client_secret=DUMMY_CLIENT_SECRET,
            github_webhook_secret="w" * 32,
            app_base_url="https://codesage.example",
            token_encryption_keys=DUMMY_KEY,
        )
    )
    api = build_api(app, t.world)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://codesage.example",
        cookies={"__Host-codesage_session": api.sessions.add()},
    ) as browser:
        answers = [
            await browser.put(_url(t.repo_a), json=ON),
            await browser.put(_url(t.repo_a), json=OFF),
        ]

    # Local-only until rate limiting exists (Phase 4.5): switching on asks
    # GitHub, which nobody should be able to trigger at will from outside.
    assert [r.status_code for r in answers] == [404, 404]
    assert api.sessions.asked == []
    assert _questions(t) == 0
    assert set((await _switches(t)).values()) == {False}
