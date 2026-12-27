"""``/api/v1/admin`` over HTTP: who gets in, what is recorded, what is shown."""

import io
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.api.routes import admin as admin_routes
from app.core.config import Settings
from app.core.errors import NotFoundError, ServiceUnavailableError
from app.core.logging import configure_logging
from app.main import create_app
from app.repositories import admin as admin_queries
from app.repositories import audit_log
from app.repositories.context import AdminContext
from app.services.admin import AdminService
from support.accounts import SessionFactory, all_credentials, all_sessions
from support.authz import (
    ALICE_GITHUB_ID,
    ALICE_LOGIN,
    BOB_GITHUB_ID,
    BOB_LOGIN,
    CSRF,
    Api,
    TwoTenants,
    build_api,
    signed_in,
    two_tenants,
    without_request_id,
)
from support.installations import (
    LOGIN_MARKER,
    REPO_A,
    REPO_B,
    REPO_C,
    REPO_NAME_MARKER,
)

SettingsFactory = Callable[..., Settings]

ADMIN = "/api/v1/admin"
AUDIT = f"{ADMIN}/audit-log"
REPOSITORIES = f"{ADMIN}/repositories"
ME = "/api/v1/me"
# What the framework itself answers for an address that does not exist.
PLAIN_404 = {"error": {"code": "not_found", "message": "Not Found"}}
METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


@pytest.fixture
async def t(session_factory: SessionFactory) -> TwoTenants:
    return await two_tenants(session_factory)


@pytest.fixture
def api(make_settings: SettingsFactory, t: TwoTenants) -> Api:
    """Alice is the administrator. Bob is an ordinary user."""
    return build_api(create_app(make_settings()), t.world, ALICE_GITHUB_ID)


async def _rows(t: TwoTenants) -> list[dict[str, Any]]:
    async with t.world.factory() as session:
        found = await session.execute(text("SELECT * FROM audit_log ORDER BY id"))
        return [dict(row) for row in found.mappings()]


def _logs(buffer: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in buffer.getvalue().splitlines()]


# --- The administrator ----------------------------------------------------------


async def test_admin_sees_every_repository_of_every_account(
    api: Api, t: TwoTenants
) -> None:
    async with api.browser(t.alice) as browser:
        response = await browser.get(REPOSITORIES)

    assert response.status_code == 200
    body = response.json()
    # Alice has no access to 703 as a user. As admin she sees that it exists.
    assert [r["github_repository_id"] for r in body["repositories"]] == [
        REPO_A,
        REPO_B,
        REPO_C,
    ]
    assert body["next_after"] is None
    first = body["repositories"][0]
    assert first == {
        "id": t.repo_a,
        "github_repository_id": REPO_A,
        "full_name": f"{REPO_NAME_MARKER}/{REPO_A}",
        "private": True,
        "reviews_enabled": False,
        "sandbox_approved": False,
        "removed": False,
        "installation_id": first["installation_id"],
        "account_login": LOGIN_MARKER,
        "installation_suspended": False,
        "installation_uninstalled": False,
    }
    assert response.headers["cache-control"] == "no-store"


async def test_being_admin_changes_nothing_about_the_users_own_view(
    api: Api, t: TwoTenants
) -> None:
    # Admin rights are for the admin routes. On the ordinary routes Alice
    # is a user like any other and Bob's repository does not exist for her.
    async with api.browser(t.alice) as browser:
        listed = (await browser.get("/api/v1/repos")).json()
        foreign = await browser.get(f"/api/v1/repos/{t.repo_c}")

    assert [r["id"] for r in listed["repositories"]] == [t.repo_a, t.repo_b]
    assert foreign.status_code == 404


async def test_admin_list_shows_removed_and_inactive_ones_too(
    api: Api, t: TwoTenants
) -> None:
    await t.world.execute(
        "UPDATE repositories SET removed_at = now() WHERE id = :id", id=t.repo_a
    )
    await t.world.execute(
        "UPDATE installations SET suspended_at = now() WHERE id = "
        "(SELECT installation_id FROM repositories WHERE id = :id)",
        id=t.repo_c,
    )

    async with api.browser(t.alice) as browser:
        found = {
            r["id"]: r for r in (await browser.get(REPOSITORIES)).json()["repositories"]
        }

    assert found[t.repo_a]["removed"] is True
    assert found[t.repo_b]["removed"] is False
    assert found[t.repo_c]["installation_suspended"] is True
    assert found[t.repo_a]["installation_suspended"] is False


async def test_admin_lists_in_pages(api: Api, t: TwoTenants) -> None:
    async with api.browser(t.alice) as browser:
        first = (await browser.get(REPOSITORIES, params={"limit": 2})).json()
        second = (
            await browser.get(
                REPOSITORIES, params={"limit": 2, "after": first["next_after"]}
            )
        ).json()

    assert [r["id"] for r in first["repositories"]] == [t.repo_a, t.repo_b]
    assert first["next_after"] == t.repo_b
    assert [r["id"] for r in second["repositories"]] == [t.repo_c]
    assert second["next_after"] is None


@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"limit": 101}, {"after": 0}, {"before": -1}, {"limit": "x"}],
)
async def test_admin_lists_refuse_paging_values_out_of_range(
    api: Api, t: TwoTenants, params: dict[str, Any]
) -> None:
    async with api.browser(t.alice) as browser:
        responses = [
            await browser.get(REPOSITORIES, params=params),
            await browser.get(AUDIT, params=params),
        ]

    assert 422 in [r.status_code for r in responses]
    assert all(r.status_code in {200, 422} for r in responses)


@pytest.mark.parametrize("limit", [0, -1, 102, True, None, "10"])
async def test_the_admin_query_itself_refuses_a_page_size_out_of_range(
    t: TwoTenants, limit: object
) -> None:
    admin = await t.world.admins(ALICE_GITHUB_ID).authorize(
        t.alice,
        action="admin.repositories.read",
        method="GET",
        route="/api/v1/admin/repositories",
        request_id="request-0001",
    )

    async with t.world.factory() as session, session.begin():
        with pytest.raises(ValueError, match="limit"):
            await admin_queries.list_all_repositories(
                session,
                admin,
                limit=limit,  # type: ignore[arg-type]
            )


async def test_the_admin_queries_never_return_more_than_they_were_asked_for(
    t: TwoTenants,
) -> None:
    service = t.world.admins(ALICE_GITHUB_ID)
    values = {
        "action": "admin.repositories.read",
        "method": "GET",
        "route": "/api/v1/admin/repositories",
        "request_id": "request-0001",
    }
    for _ in range(4):
        admin = await service.authorize(t.alice, **values)

    async with t.world.factory() as session, session.begin():
        repositories = await admin_queries.list_all_repositories(
            session, admin, limit=2
        )
        entries = await audit_log.list_entries(session, admin, limit=3)

    assert [r.repository_id for r in repositories] == [t.repo_a, t.repo_b]
    assert len(entries) == 3


# --- The audit log --------------------------------------------------------------


async def test_every_admin_request_is_recorded_once(api: Api, t: TwoTenants) -> None:
    async with api.browser(t.alice) as browser:
        response = await browser.get(
            REPOSITORIES, headers={"X-Request-ID": "request-id-0001"}
        )

    assert response.status_code == 200
    # ONE row, although the route names the dependency a second time to
    # receive the admin it returns.
    (row,) = await _rows(t)
    assert row == {
        "id": row["id"],
        "occurred_at": t.world.clock(),
        "actor_user_id": t.alice.user_id,
        "actor_github_user_id": ALICE_GITHUB_ID,
        "action": "admin.repositories.read",
        "method": "GET",
        "route": "/api/v1/admin/repositories",
        "target_type": None,
        "target_id": None,
        "request_id": "request-id-0001",
    }


async def test_the_record_holds_the_route_not_the_address_that_was_typed(
    api: Api, t: TwoTenants
) -> None:
    async with api.browser(t.alice) as browser:
        await browser.get(
            REPOSITORIES,
            params={"limit": 5, "note": "SECRET-IN-QUERY-MUST-NOT-BE-STORED"},
        )
        await browser.get(f"{ADMIN}/some/SECRET-IN-PATH-MUST-NOT-BE-STORED")

    rows = await _rows(t)
    assert [row["route"] for row in rows] == [
        "/api/v1/admin/repositories",
        "/api/v1/admin/{rest:path}",
    ]
    assert "SECRET-IN" not in json.dumps(rows, default=str)


async def test_admin_reads_the_audit_log_newest_first(api: Api, t: TwoTenants) -> None:
    async with api.browser(t.alice) as browser:
        await browser.get(REPOSITORIES)
        response = await browser.get(AUDIT)

    assert response.status_code == 200
    body = response.json()
    # Reading the log is itself in the log, and it is the newest entry.
    assert [e["action"] for e in body["entries"]] == [
        "admin.audit_log.read",
        "admin.repositories.read",
    ]
    assert body["next_before"] is None
    entry = body["entries"][0]
    assert set(entry) == {
        "id",
        "occurred_at",
        "actor_user_id",
        "actor_github_user_id",
        "action",
        "method",
        "route",
        "target_type",
        "target_id",
        "request_id",
    }
    assert entry["actor_user_id"] == t.alice.user_id
    assert entry["route"] == "/api/v1/admin/audit-log"


async def test_audit_log_in_pages(api: Api, t: TwoTenants) -> None:
    async with api.browser(t.alice) as browser:
        for _ in range(3):
            await browser.get(REPOSITORIES)
        first = (await browser.get(AUDIT, params={"limit": 2})).json()
        second = (
            await browser.get(
                AUDIT, params={"limit": 2, "before": first["next_before"]}
            )
        ).json()

    assert [e["action"] for e in first["entries"]] == [
        "admin.audit_log.read",
        "admin.repositories.read",
    ]
    assert first["next_before"] == first["entries"][-1]["id"]
    ids = [e["id"] for e in first["entries"] + second["entries"]]
    assert ids == sorted(ids, reverse=True)
    assert len(set(ids)) == len(ids) == 4


async def test_the_record_is_written_before_the_route_runs(
    api: Api, t: TwoTenants, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[int] = []

    async def failing(*args: Any, **kwargs: Any) -> Any:
        # The row is already there when the route's query starts.
        seen.append(len(await _rows(t)))
        raise RuntimeError("the route's own work fails")

    monkeypatch.setattr(admin_queries, "list_all_repositories", failing)

    async with api.browser(t.alice) as browser:
        response = await browser.get(REPOSITORIES)

    assert response.status_code == 500
    assert seen == [1]
    # The failed request stays on record.
    assert [row["action"] for row in await _rows(t)] == ["admin.repositories.read"]


async def test_the_record_is_committed_on_its_own(
    committing_sessions: SessionFactory,
    make_settings: SettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = await two_tenants(committing_sessions)
    api = build_api(create_app(make_settings()), live.world, ALICE_GITHUB_ID)
    seen: list[int] = []

    async def failing(*args: Any, **kwargs: Any) -> Any:
        # Looked at from ANOTHER connection: visible means committed.
        seen.append(len(await _rows(live)))
        raise RuntimeError("the route's own work fails")

    monkeypatch.setattr(admin_queries, "list_all_repositories", failing)

    async with api.browser(live.alice) as browser:
        response = await browser.get(REPOSITORIES)

    assert response.status_code == 500
    assert seen == [1]
    assert len(await _rows(live)) == 1


# --- No record, no action -------------------------------------------------------


class _Spy(AdminService):
    """The real service; counts how often a route's own work was started."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.route_work = 0

    async def audit_entries(self, *args: Any, **kwargs: Any) -> Any:
        self.route_work += 1
        return await super().audit_entries(*args, **kwargs)

    async def repositories(self, *args: Any, **kwargs: Any) -> Any:
        self.route_work += 1
        return await super().repositories(*args, **kwargs)


def _spy(api: Api, t: TwoTenants) -> _Spy:
    spy = _Spy(
        t.world.factory,
        admin_github_ids=frozenset({ALICE_GITHUB_ID}),
        clock=t.world.clock,
    )
    api.app.state.admin_service = spy
    return spy


@pytest.mark.parametrize(
    "error",
    [
        OperationalError("INSERT", {}, Exception("host=db-internal password=hunter2")),
        ConnectionRefusedError("connect to 10.0.0.5:5432 refused"),
        TimeoutError("timed out"),
    ],
    ids=["database-error", "connection-refused", "timeout"],
)
@pytest.mark.parametrize("path", [AUDIT, REPOSITORIES])
async def test_if_the_record_cannot_be_written_nothing_happens(
    api: Api,
    t: TwoTenants,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    path: str,
) -> None:
    spy = _spy(api, t)
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(audit_log, "add_entry", broken)

    async with api.browser(t.alice) as browser:
        response = await browser.get(path)

    assert response.status_code == 503
    assert without_request_id(response.json()) == {
        "error": {
            "code": "service_unavailable",
            "message": "The action could not be recorded.",
        }
    }
    # The route's code never ran, and nothing of the repositories or the
    # log is in the answer.
    assert spy.route_work == 0
    assert REPO_NAME_MARKER not in response.text
    assert "entries" not in response.text
    # What the driver said stays out of the answer AND out of the log.
    for secret in ("hunter2", "db-internal", "10.0.0.5"):
        assert secret not in response.text
        assert secret not in buffer.getvalue()
    (failure,) = [
        line for line in _logs(buffer) if line["event"] == "audit_write_failed"
    ]
    assert failure["error_type"] == type(error).__name__
    assert failure["user_id"] == t.alice.user_id
    assert failure["level"] == "error"


async def test_if_the_database_refuses_the_record_nothing_happens(
    api: Api, t: TwoTenants
) -> None:
    spy = _spy(api, t)
    # Not a stand-in this time: the real INSERT, refused by the real
    # database (a constraint added for this test and rolled back with it).
    await t.world.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT refuse_all_for_this_test CHECK (false) "
        "NOT VALID"
    )

    async with api.browser(t.alice) as browser:
        response = await browser.get(REPOSITORIES)

    assert response.status_code == 503
    assert spy.route_work == 0
    assert await _rows(t) == []


async def test_a_failed_record_is_not_retried_behind_the_callers_back(
    api: Api, t: TwoTenants, monkeypatch: pytest.MonkeyPatch
) -> None:
    _spy(api, t)
    calls = 0

    async def broken(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise OperationalError("INSERT", {}, Exception("x"))

    monkeypatch.setattr(audit_log, "add_entry", broken)

    async with api.browser(t.alice) as browser:
        await browser.get(REPOSITORIES)

    assert calls == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"action": "Not A Name"},
        {"action": "audit_log.read"},
        {"action": "user.audit_log.read"},
        {"action": "admin"},
        {"action": ""},
        {"method": "TRACE"},
        {"method": "get"},
        {"route": ""},
        {"route": "/" + "x" * 200},
    ],
)
async def test_a_record_that_would_be_malformed_stops_the_request(
    t: TwoTenants, changes: dict[str, str]
) -> None:
    service = t.world.admins(ALICE_GITHUB_ID)
    values = {
        "action": "admin.audit_log.read",
        "method": "GET",
        "route": "/api/v1/admin/audit-log",
        "request_id": "request-0001",
        **changes,
    }

    with pytest.raises(ServiceUnavailableError):
        await service.authorize(t.alice, **values)

    assert await _rows(t) == []


# --- Everybody else ---------------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize(
    "path",
    [AUDIT, REPOSITORIES, f"{ADMIN}/nothing-here", f"{ADMIN}/", f"{ADMIN}/a/b/c"],
)
async def test_for_a_normal_user_the_admin_routes_do_not_exist(
    api: Api, t: TwoTenants, method: str, path: str
) -> None:
    async with api.browser(t.bob) as browser:
        response = await browser.request(method, path)
        elsewhere = await browser.request(method, "/api/v1/no-such-address")

    assert response.status_code == 404
    if method == "GET":
        # The same words as for an address that was never there.
        assert without_request_id(response.json()) == PLAIN_404
        assert without_request_id(elsewhere.json()) == PLAIN_404
    assert response.headers.keys() == elsewhere.headers.keys()
    assert response.headers["content-length"] == elsewhere.headers["content-length"]
    assert await _rows(t) == []


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("path", [AUDIT, REPOSITORIES, f"{ADMIN}/nothing-here"])
async def test_for_a_visitor_the_admin_routes_do_not_exist(
    api: Api, t: TwoTenants, method: str, path: str
) -> None:
    async with api.browser() as browser:
        response = await browser.request(method, path)

    # Not 401 ("sign in and try again") and not 405 ("right address,
    # wrong method"): both would say that there is something here.
    assert response.status_code == 404
    assert without_request_id(response.json()) == PLAIN_404
    assert await _rows(t) == []


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("path", [AUDIT, REPOSITORIES, f"{ADMIN}/nothing-here"])
async def test_a_normal_users_changing_request_gets_nowhere(
    api: Api, t: TwoTenants, method: str, path: str
) -> None:
    async with api.browser(t.bob) as browser:
        with_proof = await browser.request(method, path, headers=api.csrf(t.bob))
        without_proof = await browser.request(method, path)

    assert with_proof.status_code == 404
    assert without_request_id(with_proof.json()) == PLAIN_404
    # Without the CSRF header the request is refused even earlier, by the
    # same check as on every route that can change something.
    assert without_proof.status_code == 403
    assert without_proof.json()["error"]["code"] == "csrf_failed"
    assert await _rows(t) == []


async def test_a_refused_attempt_is_logged_but_not_recorded(
    api: Api, t: TwoTenants
) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    async with api.browser(t.bob) as bob, api.browser() as visitor:
        await bob.get(AUDIT)
        await visitor.get(REPOSITORIES)

    denied = [line for line in _logs(buffer) if line["event"] == "admin_access_denied"]
    assert [(d["user_id"], d["action"], d["level"]) for d in denied] == [
        (t.bob.user_id, "admin.audit_log.read", "warning"),
        (None, "admin.repositories.read", "warning"),
    ]
    # Only an admin can add to the table; anybody else could fill it up.
    assert await _rows(t) == []
    assert BOB_LOGIN not in buffer.getvalue()


@pytest.mark.parametrize(
    "extra",
    [
        {"headers": {"X-Admin": "true"}},
        {"headers": {"X-GitHub-User-Id": str(ALICE_GITHUB_ID)}},
        {"headers": {"X-User-Id": "1", "X-Forwarded-User": ALICE_LOGIN}},
        {"headers": {"Authorization": f"Bearer {ALICE_GITHUB_ID}"}},
        {"params": {"admin": "true", "github_user_id": ALICE_GITHUB_ID}},
        {"params": {"is_admin": "1", "user_id": 1}},
        {"cookies": {"admin": "true", "github_user_id": str(ALICE_GITHUB_ID)}},
    ],
)
async def test_nothing_a_request_carries_makes_its_sender_an_admin(
    api: Api, t: TwoTenants, extra: dict[str, Any]
) -> None:
    async with api.browser(t.bob) as browser:
        for name, value in extra.pop("cookies", {}).items():
            browser.cookies.set(name, value)
        response = await browser.get(REPOSITORIES, **extra)
        me = (await browser.get(ME, **extra)).json()

    assert response.status_code == 404
    assert me["is_admin"] is False
    assert await _rows(t) == []


async def test_our_own_user_id_is_not_a_github_id(
    make_settings: SettingsFactory, t: TwoTenants
) -> None:
    # The setting lists GITHUB ids. Bob's id in our own table is a small
    # number; listing that number must not make Bob an admin.
    api = build_api(create_app(make_settings()), t.world, t.bob.user_id)

    async with api.browser(t.bob) as browser:
        response = await browser.get(REPOSITORIES)
        me = (await browser.get(ME)).json()

    assert t.bob.user_id != BOB_GITHUB_ID
    assert response.status_code == 404
    assert me["is_admin"] is False


async def test_without_the_setting_nobody_is_an_admin(
    make_settings: SettingsFactory, t: TwoTenants
) -> None:
    api = build_api(create_app(make_settings()), t.world)

    async with api.browser(t.alice) as alice, api.browser(t.bob) as bob:
        answers = [await alice.get(AUDIT), await bob.get(AUDIT)]

    assert [r.status_code for r in answers] == [404, 404]


async def test_admin_rights_end_when_the_id_leaves_the_setting(
    make_settings: SettingsFactory, t: TwoTenants
) -> None:
    app = create_app(make_settings())
    api = build_api(app, t.world, ALICE_GITHUB_ID)
    async with api.browser(t.alice) as browser:
        assert (await browser.get(REPOSITORIES)).status_code == 200

        # The next start of the application, with Alice no longer listed.
        # Her session is the same one.
        app.state.admin_service = t.world.admins(BOB_GITHUB_ID)

        assert (await browser.get(REPOSITORIES)).status_code == 404
        assert (await browser.get(ME)).json()["is_admin"] is False


async def test_the_service_itself_refuses_a_non_admin(t: TwoTenants) -> None:
    service = t.world.admins(ALICE_GITHUB_ID)
    values = {
        "action": "admin.audit_log.read",
        "method": "GET",
        "route": "/api/v1/admin/audit-log",
        "request_id": "request-0001",
    }

    for user in (t.bob, None, signed_in(t.alice.user_id, BOB_GITHUB_ID, ALICE_LOGIN)):
        with pytest.raises(NotFoundError):
            await service.authorize(user, **values)
    admin = await service.authorize(t.alice, **values)

    assert type(admin) is AdminContext
    assert (admin.user_id, admin.github_user_id) == (t.alice.user_id, ALICE_GITHUB_ID)


async def test_what_a_non_admin_cannot_call_with_a_borrowed_context(
    t: TwoTenants,
) -> None:
    # The service's read methods take the proof, not a user.
    service = t.world.admins(ALICE_GITHUB_ID)

    for not_a_proof in (t.bob, None, object(), "admin", t.alice):
        with pytest.raises(TypeError, match="AdminContext"):
            await service.repositories(not_a_proof, limit=10)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="AdminContext"):
            await service.audit_entries(not_a_proof, limit=10)  # type: ignore[arg-type]


# --- /me ------------------------------------------------------------------------


async def test_me_tells_the_frontend_who_is_an_admin(api: Api, t: TwoTenants) -> None:
    async with api.browser(t.alice) as alice, api.browser(t.bob) as bob:
        hers = (await alice.get(ME)).json()
        his = (await bob.get(ME)).json()

    assert hers["is_admin"] is True
    assert his["is_admin"] is False
    # Asking who you are is not an admin action.
    assert await _rows(t) == []


# --- The catch-all ----------------------------------------------------------------


async def test_an_admins_request_to_an_unknown_admin_address_is_404_and_recorded(
    api: Api, t: TwoTenants
) -> None:
    async with api.browser(t.alice) as browser:
        get = await browser.get(f"{ADMIN}/nothing-here")
        post = await browser.post(AUDIT, headers=api.csrf(t.alice))
        unproven = await browser.post(AUDIT)

    assert get.status_code == 404
    assert post.status_code == 404
    # Without the CSRF header an admin's changing request is refused like
    # everybody's, and before anything is recorded.
    assert unproven.status_code == 403
    assert [(row["action"], row["method"]) for row in await _rows(t)] == [
        ("admin.unknown_address.request", "GET"),
        ("admin.unknown_address.request", "POST"),
    ]


async def test_the_catch_all_does_not_swallow_the_rest_of_the_api(
    api: Api, t: TwoTenants
) -> None:
    async with api.browser(t.alice) as browser:
        answers = {
            path: (await browser.get(path)).status_code
            for path in (
                "/api/v1/health",
                ME,
                "/api/v1/repos",
                "/api/v1/administrator",
                "/api/v1/admin-tools",
            )
        }

    assert answers == {
        "/api/v1/health": 200,
        ME: 200,
        "/api/v1/repos": 200,
        "/api/v1/administrator": 404,
        "/api/v1/admin-tools": 404,
    }
    # None of these is an admin request.
    assert await _rows(t) == []


# --- No credentials, tokens or secrets --------------------------------------------


async def test_no_admin_answer_contains_a_token_a_session_or_a_key(
    api: Api, t: TwoTenants
) -> None:
    credentials = await all_credentials(t.world.factory)
    sessions = await all_sessions(t.world.factory)
    assert len(credentials) == 2 and sessions
    forbidden = {
        "dummy-test-only-access-of-",
        "dummy-test-only-refresh-of-",
        "gAAAA",  # how every Fernet ciphertext begins
        *(c.access_token_encrypted for c in credentials),
        *(c.refresh_token_encrypted for c in credentials if c.refresh_token_encrypted),
        *(s.token_sha256.hex() for s in sessions),
        *api.sessions.users,  # the session tokens of this test's browsers
    }

    async with api.browser(t.alice) as browser:
        answers = [
            await browser.get(REPOSITORIES),
            await browser.get(AUDIT),
            await browser.get(AUDIT, params={"limit": 1}),
            await browser.get(f"{ADMIN}/users"),
            await browser.get(f"{ADMIN}/credentials"),
            await browser.get(f"{ADMIN}/sessions"),
        ]
        forbidden |= set(api.sessions.users)
        forbidden.add(api.csrf(t.alice)[CSRF])

    assert [r.status_code for r in answers] == [200, 200, 200, 404, 404, 404]
    for response in answers:
        for value in forbidden:
            assert value not in response.text
        assert "set-cookie" not in response.headers
        # Users appear as ids. Not even a login name of a user is shown.
        assert ALICE_LOGIN not in response.text
        assert BOB_LOGIN not in response.text


def test_no_admin_answer_has_a_field_for_a_secret() -> None:
    models: list[type[BaseModel]] = [
        admin_routes.AuditLogItem,
        admin_routes.AuditLogList,
        admin_routes.AdminRepositoryItem,
        admin_routes.AdminRepositoryList,
    ]
    names = {name for model in models for name in model.model_fields}

    assert names == {
        "entries",
        "next_before",
        "repositories",
        "next_after",
        "id",
        "occurred_at",
        "actor_user_id",
        "actor_github_user_id",
        "action",
        "method",
        "route",
        "target_type",
        "target_id",
        "request_id",
        "github_repository_id",
        "full_name",
        "private",
        "reviews_enabled",
        "sandbox_approved",
        "removed",
        "installation_id",
        "account_login",
        "installation_suspended",
        "installation_uninstalled",
    }
    for name in names:
        for part in ("token", "secret", "password", "key", "session", "csrf", "hash"):
            assert part not in name, name


async def test_admin_requests_log_ids_and_no_names(api: Api, t: TwoTenants) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    async with api.browser(t.alice) as browser:
        await browser.get(REPOSITORIES)
        await browser.get(AUDIT)

    logged = buffer.getvalue()
    for name in (REPO_NAME_MARKER, LOGIN_MARKER, ALICE_LOGIN, BOB_LOGIN):
        assert name not in logged
    requests = [line for line in _logs(buffer) if line["event"] == "admin_request"]
    assert [r["action"] for r in requests] == [
        "admin.repositories.read",
        "admin.audit_log.read",
    ]
    assert set(requests[0]) == {
        "event",
        "user_id",
        "action",
        "audit_id",
        "request_id",
        "level",
        "logger",
        "timestamp",
    }


async def test_admin_routes_do_not_exist_where_nobody_can_sign_in(
    make_settings: SettingsFactory, t: TwoTenants, app_key_file: Path
) -> None:
    from support.keys import DUMMY_KEY
    from support.oauth import CLIENT_ID, DUMMY_CLIENT_SECRET

    app = create_app(
        make_settings(
            app_env="production",
            github_app_client_id=CLIENT_ID,
            github_app_private_key_path=app_key_file,
            github_app_client_secret=DUMMY_CLIENT_SECRET,
            github_webhook_secret="w" * 32,
            app_base_url="https://codesage.example",
            token_encryption_keys=DUMMY_KEY,
            admin_github_ids=str(ALICE_GITHUB_ID),
        )
    )
    api = build_api(app, t.world, ALICE_GITHUB_ID)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://codesage.example",
        cookies={
            "codesage_session": api.sessions.add(),
            "__Host-codesage_session": "x",
        },
    ) as browser:
        answers = [await browser.get(AUDIT), await browser.get(REPOSITORIES)]

    assert [r.status_code for r in answers] == [404, 404]
    assert api.sessions.asked == []
    assert await _rows(t) == []
