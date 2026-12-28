"""``GET / POST / DELETE /api/v1/repos/{repo_id}/consent`` over HTTP.

The real app, routes and services on the test database. Two stand-ins:
the session lookup (so a test can say who is signed in) and GitHub (so a
test can say what GitHub answers about that user).

The world of ``support.authz.two_tenants``:

    installation 4242: repositories 701, 702     installation 5151: 703
    ALICE: 701 admin, 702 read                   BOB: 703 write
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core.config import Settings
from app.github.errors import (
    GitHubAppError,
    GitHubUnavailableError,
    ListingTooLargeError,
)
from app.main import create_app
from app.models import AuditLog, RepoConsent
from app.services.sessions import SignedInUser
from support.access import StubGitHub
from support.accounts import SessionFactory
from support.authz import (
    ALICE_GITHUB_ID,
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
from support.installations import INSTALLATION_ID, REPO_A
from support.keys import DUMMY_KEY
from support.oauth import CLIENT_ID, DUMMY_CLIENT_SECRET

SettingsFactory = Callable[..., Settings]

NOT_FOUND = {"error": {"code": "not_found", "message": "Resource not found."}}
ROUTE = "/api/v1/repos/{repo_id}/consent"


def _url(repository_id: int) -> str:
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


async def _rows(t: TwoTenants) -> list[RepoConsent]:
    async with t.world.factory() as session:
        found = await session.execute(select(RepoConsent).order_by(RepoConsent.id))
        return list(found.scalars())


async def _audit(t: TwoTenants) -> list[AuditLog]:
    async with t.world.factory() as session:
        found = await session.execute(select(AuditLog).order_by(AuditLog.id))
        return list(found.scalars())


def _granted_at(t: TwoTenants) -> str:
    return t.world.clock().isoformat().replace("+00:00", "Z")


# --- The three requests -----------------------------------------------------------


async def test_an_administrator_gives_reads_and_withdraws_consent(
    api: Api, t: TwoTenants
) -> None:
    url = _url(t.repo_a)
    off = {
        "repository_id": t.repo_a,
        "active": False,
        "current_text_version": "v1",
        "granted_at": None,
        "granted_by_you": False,
        "reviews_enabled": False,
        "can_change": True,
    }
    on = {**off, "active": True, "granted_at": _granted_at(t), "granted_by_you": True}

    async with api.browser(t.alice) as browser:
        before = await browser.get(url)
        given = await browser.post(url, json=ACCEPT_V1, headers=api.csrf(t.alice))
        during = await browser.get(url)
        withdrawn = await browser.delete(url, headers=api.csrf(t.alice))
        after = await browser.get(url)

    answers = [before, given, during, withdrawn, after]
    assert [r.status_code for r in answers] == [200] * 5
    # Each answer is the whole state, and nothing else.
    assert [r.json() for r in answers] == [off, on, on, off, off]
    (row,) = await _rows(t)
    assert (row.granted_by_user_id, row.revoked_by_user_id, row.revoke_reason) == (
        t.alice.user_id,
        t.alice.user_id,
        "user",
    )
    # GitHub was asked for the two changes, and for neither of the reads.
    assert _questions(t) == 2


async def test_no_answer_is_stored_by_a_browser(api: Api, t: TwoTenants) -> None:
    url = _url(t.repo_a)
    async with api.browser(t.alice) as browser, api.browser(t.bob) as stranger:
        answers = [
            await browser.get(url),
            await browser.post(url, json=ACCEPT_V1, headers=api.csrf(t.alice)),
            await browser.delete(url, headers=api.csrf(t.alice)),
            await browser.post(url, json=ACCEPT_V1),
            await stranger.get(url),
            await stranger.delete(url, headers=api.csrf(t.bob)),
            await browser.post(url, json={}, headers=api.csrf(t.alice)),
        ]

    assert [r.status_code for r in answers] == [200, 200, 200, 403, 404, 404, 422]
    assert {r.headers["cache-control"] for r in answers} == {"no-store"}
    assert all("set-cookie" not in r.headers for r in answers)


async def test_the_answers_hold_no_name_no_token_and_nobody_else(
    api: Api, t: TwoTenants
) -> None:
    url = _url(t.repo_a)
    async with api.browser(t.alice) as browser:
        answers = [
            await browser.post(url, json=ACCEPT_V1, headers=api.csrf(t.alice)),
            await browser.get(url),
            await browser.delete(url, headers=api.csrf(t.alice)),
        ]

    for response in answers:
        assert set(response.json()) == {
            "repository_id",
            "active",
            "current_text_version",
            "granted_at",
            "granted_by_you",
            "reviews_enabled",
            "can_change",
        }
        for forbidden in (
            ALICE_LOGIN,
            BOB_LOGIN,
            str(ALICE_GITHUB_ID),
            str(INSTALLATION_ID),
            str(REPO_A),
            "dummy-test-only",
            api.tokens[t.alice.user_id],
            api.csrf(t.alice)[CSRF],
        ):
            assert forbidden not in response.text, forbidden


# --- Who ---------------------------------------------------------------------------


async def test_without_a_session_the_answer_is_401(api: Api, t: TwoTenants) -> None:
    url = _url(t.repo_a)
    async with api.browser() as nobody:
        answers = [
            await nobody.get(url),
            await nobody.post(url, json=ACCEPT_V1),
            await nobody.delete(url),
        ]

    assert [r.status_code for r in answers] == [401, 401, 401]
    assert {r.json()["error"]["code"] for r in answers} == {"unauthorized"}
    assert await _rows(t) == []
    assert _questions(t) == 0


async def test_a_reader_reads_the_state_and_changes_nothing(
    api: Api, t: TwoTenants
) -> None:
    # Alice reads repository 702.
    url = _url(t.repo_b)
    async with api.browser(t.alice) as browser:
        state = await browser.get(url)
        give = await browser.post(url, json=ACCEPT_V1, headers=api.csrf(t.alice))
        withdraw = await browser.delete(url, headers=api.csrf(t.alice))

    assert state.status_code == 200
    assert (state.json()["active"], state.json()["can_change"]) == (False, False)
    # "Not allowed" is told as "not found", like everywhere else.
    assert [give.status_code, withdraw.status_code] == [404, 404]
    assert without_request_id(give.json()) == NOT_FOUND
    assert without_request_id(withdraw.json()) == NOT_FOUND
    assert await _rows(t) == []
    assert _questions(t) == 0


async def test_another_tenants_repository_does_not_exist(
    api: Api, t: TwoTenants
) -> None:
    async with api.browser(t.alice) as alice:
        given = await alice.post(
            _url(t.repo_a), json=ACCEPT_V1, headers=api.csrf(t.alice)
        )
    assert given.status_code == 200

    # Bob, the other tenant: 701 has a consent, 702 has none, and one id
    # is nobody's. He cannot tell the three apart.
    async with api.browser(t.bob) as bob:
        answers = [
            await bob.request(method, _url(repository_id), **kwargs)
            for repository_id in (t.repo_a, t.repo_b, NO_SUCH_ID)
            for method, kwargs in (
                ("GET", {}),
                ("POST", {"json": ACCEPT_V1, "headers": api.csrf(t.bob)}),
                ("DELETE", {"headers": api.csrf(t.bob)}),
            )
        ]

    assert {r.status_code for r in answers} == {404}
    assert {str(without_request_id(r.json())) for r in answers} == {str(NOT_FOUND)}
    (row,) = await _rows(t)
    assert row.revoked_at is None
    # Bob's questions never reached GitHub.
    assert _github(t, t.bob).finds == 0


async def test_githubs_no_is_told_as_not_found(api: Api, t: TwoTenants) -> None:
    # Stored: admin. GitHub, asked now: write.
    _github(t).installations[INSTALLATION_ID][REPO_A] = "write"

    async with api.browser(t.alice) as browser:
        response = await browser.post(
            _url(t.repo_a), json=ACCEPT_V1, headers=api.csrf(t.alice)
        )

    assert response.status_code == 404
    assert without_request_id(response.json()) == NOT_FOUND
    assert await _rows(t) == []


# --- CSRF --------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["POST", "DELETE"])
async def test_a_change_without_the_csrf_header_is_refused_and_changes_nothing(
    api: Api, t: TwoTenants, method: str
) -> None:
    url = _url(t.repo_a)
    async with api.browser(t.alice) as browser:
        await browser.post(url, json=ACCEPT_V1, headers=api.csrf(t.alice))
        asked = _questions(t)
        async with api.browser(t.bob):
            pass  # (Bob's browser exists, so his token below is a real one.)
        answers = [
            # What a page of another site could make Alice's browser send:
            # her cookie, but no header (or a guessed one).
            await browser.request(method, url, json=ACCEPT_V1),
            await browser.request(method, url, json=ACCEPT_V1, headers={CSRF: ""}),
            await browser.request(
                method, url, json=ACCEPT_V1, headers={CSRF: "x" * 43}
            ),
            # Somebody else's valid token.
            await browser.request(method, url, json=ACCEPT_V1, headers=api.csrf(t.bob)),
        ]

    assert [r.status_code for r in answers] == [403, 403, 403, 403]
    assert {r.json()["error"]["code"] for r in answers} == {"csrf_failed"}
    # Refused before anything: GitHub not asked, the consent untouched.
    assert _questions(t) == asked
    (row,) = await _rows(t)
    assert row.revoked_at is None
    assert await _audit(t) == []


async def test_reading_needs_no_csrf_header(api: Api, t: TwoTenants) -> None:
    async with api.browser(t.alice) as browser:
        response = await browser.get(_url(t.repo_a))

    assert response.status_code == 200


# --- The body ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"consent_text_version": "v1"},
        {"accepted": True},
        {"consent_text_version": "v1", "accepted": False},
        {"consent_text_version": "v1", "accepted": 1},
        {"consent_text_version": "v1", "accepted": 1.0},
        {"consent_text_version": "v1", "accepted": [True]},
        {"consent_text_version": "v1", "accepted": "true"},
        {"consent_text_version": "v1", "accepted": "yes"},
        {"consent_text_version": "v1", "accepted": None},
        {"consent_text_version": 1, "accepted": True},
        {"consent_text_version": None, "accepted": True},
        {"consent_text_version": ["v1"], "accepted": True},
        {"consent_text_version": "", "accepted": True},
        {"consent_text_version": "v" + "1" * 8, "accepted": True},
        {**ACCEPT_V1, "repository_id": 1},
        {**ACCEPT_V1, "user_id": 1},
        {**ACCEPT_V1, "granted_by_user_id": 1},
        {**ACCEPT_V1, "verified": True},
        [ACCEPT_V1],
        "v1",
        None,
    ],
)
async def test_a_body_that_is_not_exactly_an_acceptance_is_refused(
    api: Api, t: TwoTenants, body: Any
) -> None:
    async with api.browser(t.alice) as browser:
        response = await browser.post(
            _url(t.repo_a), json=body, headers=api.csrf(t.alice)
        )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert await _rows(t) == []
    assert _questions(t) == 0


async def test_a_refused_body_is_not_repeated_in_the_answer(
    api: Api, t: TwoTenants
) -> None:
    marker = "MARKER-must-not-come-back-5c1e"
    async with api.browser(t.alice) as browser:
        answers = [
            await browser.post(
                _url(t.repo_a),
                json={"consent_text_version": marker, "accepted": True},
                headers=api.csrf(t.alice),
            ),
            await browser.post(
                _url(t.repo_a),
                json={**ACCEPT_V1, marker: marker},
                headers=api.csrf(t.alice),
            ),
            await browser.post(
                _url(t.repo_a),
                content=f'{{"accepted": {marker}'.encode(),
                headers={**api.csrf(t.alice), "Content-Type": "application/json"},
            ),
        ]

    assert [r.status_code for r in answers] == [422, 422, 422]
    # (The second answer names the field that is not allowed: a name the
    # caller chose. Its VALUE is never repeated.)
    assert marker not in answers[0].text
    assert marker not in answers[2].text
    assert f'"{marker}"' not in answers[1].text.replace(f'"body.{marker}"', "")


async def test_nothing_in_the_request_says_who_consents_or_for_what(
    api: Api, t: TwoTenants
) -> None:
    # Alice is the stored administrator of 701 only. A query string or a
    # header naming another user or repository changes nothing.
    async with api.browser(t.alice) as browser:
        response = await browser.post(
            _url(t.repo_a),
            params={"repo_id": t.repo_c, "user_id": t.bob.user_id},
            json=ACCEPT_V1,
            headers={**api.csrf(t.alice), "X-User-Id": str(t.bob.user_id)},
        )

    assert response.status_code == 200
    (row,) = await _rows(t)
    assert (row.repository_id, row.granted_by_user_id) == (t.repo_a, t.alice.user_id)


@pytest.mark.parametrize("repository_id", ["0", "-1", "abc", "1.5", str(2**63), "1e3"])
async def test_an_id_that_cannot_be_one_is_refused(
    api: Api, t: TwoTenants, repository_id: str
) -> None:
    url = f"/api/v1/repos/{repository_id}/consent"
    async with api.browser(t.alice) as browser:
        answers = [
            await browser.get(url),
            await browser.post(url, json=ACCEPT_V1, headers=api.csrf(t.alice)),
            await browser.delete(url, headers=api.csrf(t.alice)),
        ]

    assert [r.status_code for r in answers] == [422, 422, 422]
    assert _questions(t) == 0


# --- The version ---------------------------------------------------------------------


@pytest.mark.parametrize("version", ["v2", "V1", "v1 ", " v1", "v0", "latest"])
async def test_another_version_than_the_current_one_is_a_conflict(
    api: Api, t: TwoTenants, version: str
) -> None:
    async with api.browser(t.alice) as browser:
        response = await browser.post(
            _url(t.repo_a),
            json={"consent_text_version": version, "accepted": True},
            headers=api.csrf(t.alice),
        )

    assert response.status_code == 409
    assert without_request_id(response.json())["error"]["code"] == (
        "consent_text_mismatch"
    )
    # The page reloads the text; nothing was written, GitHub was not asked.
    assert await _rows(t) == []
    assert _questions(t) == 0


async def test_a_non_administrator_is_not_told_about_versions(
    api: Api, t: TwoTenants
) -> None:
    async with api.browser(t.bob) as bob:
        response = await bob.post(
            _url(t.repo_a),
            json={"consent_text_version": "v2", "accepted": True},
            headers=api.csrf(t.bob),
        )

    assert response.status_code == 404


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
async def test_giving_while_github_cannot_confirm_is_503(
    api: Api, t: TwoTenants, error: GitHubAppError, retry_after: str | None
) -> None:
    _down(t, error)

    async with api.browser(t.alice) as browser:
        response = await browser.post(
            _url(t.repo_a), json=ACCEPT_V1, headers=api.csrf(t.alice)
        )

    assert response.status_code == 503
    body = without_request_id(response.json())
    assert body == {
        "error": {
            "code": "service_unavailable",
            "message": (
                "GitHub could not confirm your permission right now. Try again later."
            ),
        }
    }
    assert response.headers.get("retry-after") == retry_after
    assert response.headers["cache-control"] == "no-store"
    assert await _rows(t) == []


async def test_withdrawing_during_an_outage_works_and_is_on_record(
    api: Api, t: TwoTenants
) -> None:
    url = _url(t.repo_a)
    async with api.browser(t.alice) as browser:
        await browser.post(url, json=ACCEPT_V1, headers=api.csrf(t.alice))
        _down(t, GitHubUnavailableError("rate limited", retry_after_seconds=30))

        response = await browser.delete(
            # A query string, to show it does not reach the record.
            url,
            params={"note": "MARKER-typed-by-the-caller"},
            headers=api.csrf(t.alice),
        )

    assert response.status_code == 200
    assert response.json()["active"] is False
    (row,) = await _rows(t)
    assert (row.revoke_reason, row.revoked_by_user_id) == ("user", t.alice.user_id)
    (entry,) = await _audit(t)
    assert (
        entry.actor_user_id,
        entry.actor_github_user_id,
        entry.action,
        entry.method,
        entry.route,
        entry.target_type,
        entry.target_id,
    ) == (
        t.alice.user_id,
        ALICE_GITHUB_ID,
        "consent.withdraw_unverified.github_rate_limited",
        "DELETE",
        # The route as the code declares it, not the address that was
        # typed: no id, no query string.
        ROUTE,
        "repository",
        t.repo_a,
    )
    # The same id the answer and the log lines of this request carry.
    assert entry.request_id == response.headers["x-request-id"]


async def test_withdrawing_while_the_question_cannot_be_asked_is_503(
    api: Api, t: TwoTenants
) -> None:
    url = _url(t.repo_a)
    async with api.browser(t.alice) as browser:
        await browser.post(url, json=ACCEPT_V1, headers=api.csrf(t.alice))
        _down(t, ListingTooLargeError())

        response = await browser.delete(url, headers=api.csrf(t.alice))

    # Not an outage of GitHub: no fallback.
    assert response.status_code == 503
    (row,) = await _rows(t)
    assert row.revoked_at is None
    assert await _audit(t) == []


async def test_a_request_under_way_when_the_consent_ended_is_a_conflict(
    api: Api, t: TwoTenants
) -> None:
    url = _url(t.repo_a)
    async with api.browser(t.alice) as browser:
        await browser.post(url, json=ACCEPT_V1, headers=api.csrf(t.alice))

        async def withdrawn_meanwhile() -> None:
            t.world.clock.advance(seconds=1)
            done = await browser.delete(url, headers=api.csrf(t.alice))
            assert done.status_code == 200
            t.world.clock.advance(seconds=1)

        _github(t).during_find = withdrawn_meanwhile
        response = await browser.post(url, json=ACCEPT_V1, headers=api.csrf(t.alice))

    assert response.status_code == 409
    assert without_request_id(response.json()) == {
        "error": {
            "code": "conflict",
            "message": (
                "The repository changed while GitHub was being asked. Try again."
            ),
        }
    }
    (row,) = await _rows(t)
    assert row.revoked_at is not None


# --- Where the routes exist --------------------------------------------------------


async def test_the_routes_do_not_exist_where_nobody_can_sign_in(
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
    url = _url(t.repo_a)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://codesage.example",
        cookies={"__Host-codesage_session": api.sessions.add()},
    ) as browser:
        answers = [
            await browser.get(url),
            await browser.post(url, json=ACCEPT_V1),
            await browser.delete(url),
        ]

    # Local-only until rate limiting exists (Phase 4.5): each change asks
    # GitHub, which nobody should be able to trigger at will from outside.
    assert [r.status_code for r in answers] == [404, 404, 404]
    assert api.sessions.asked == []
    assert _questions(t) == 0
    assert await _rows(t) == []


@pytest.mark.parametrize("method", ["PUT", "PATCH"])
async def test_there_is_no_other_way_to_change_a_consent(
    api: Api, t: TwoTenants, method: str
) -> None:
    async with api.browser(t.alice) as browser:
        response = await browser.request(
            method, _url(t.repo_a), json=ACCEPT_V1, headers=api.csrf(t.alice)
        )

    assert response.status_code == 405
    assert await _rows(t) == []


def test_only_the_json_value_true_is_a_yes() -> None:
    """In Python ``1 == True``. A check that compares would take
    ``"accepted": 1`` for consent; this one asks for the value itself.
    (Found by the test of the bodies above, in the first version of the
    route.)"""
    from pydantic import ValidationError

    from app.api.routes.consent import ConsentRequest

    accepted = ConsentRequest.model_validate_json(
        '{"consent_text_version": "v1", "accepted": true}'
    )
    assert accepted.accepted is True
    for value in ("1", "1.0", '"true"', "false", "null", "[true]", '{"a": true}'):
        with pytest.raises(ValidationError) as caught:
            ConsentRequest.model_validate_json(
                f'{{"consent_text_version": "v1", "accepted": {value}}}'
            )
        # The refusal does not repeat what was sent.
        assert "input_value" not in str(caught.value)
    # The interface description still says: the constant true.
    schema = ConsentRequest.model_json_schema()["properties"]["accepted"]
    assert schema.get("const") is True


# --- The waiting time of a 503 ----------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "header"),
    [
        (None, None),
        (30, "30"),
        (1, "1"),
        (0, "1"),
        (-5, "1"),
        (3600, "3600"),
        (3601, "3600"),
        (10**12, "3600"),
        # Not a whole number of seconds: no header, rather than a guess.
        (True, None),
        (30.5, None),
        ("30", None),
        ("30\r\nSet-Cookie: x=1", None),
    ],
)
def test_retry_after_is_a_bounded_number_of_seconds_or_absent(
    seconds: Any, header: str | None
) -> None:
    from app.core.errors import AppError, ServiceUnavailableError

    error = ServiceUnavailableError("Try again later.", retry_after_seconds=seconds)

    assert error.headers.get("Retry-After") == header
    assert set(error.headers) <= {"Retry-After"}
    # Every other error brings no header of its own.
    assert dict(AppError().headers) == {}
    assert dict(ServiceUnavailableError().headers) == {}


async def test_an_errors_own_header_cannot_replace_no_store(
    make_settings: SettingsFactory,
) -> None:
    from fastapi import APIRouter

    from app.core.errors import ServiceUnavailableError

    class Chatty(ServiceUnavailableError):
        @property
        def headers(self) -> dict[str, str]:
            return {"Retry-After": "5", "Cache-Control": "public, max-age=600"}

    app = create_app(make_settings())
    router = APIRouter()

    @router.get("/test-only/chatty")
    async def chatty() -> None:
        raise Chatty()

    app.include_router(router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:5174"
    ) as browser:
        response = await browser.get("/test-only/chatty")

    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert response.headers["cache-control"] == "no-store"
