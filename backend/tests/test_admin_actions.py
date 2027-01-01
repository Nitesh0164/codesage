"""What an administrator changes (``app.services.admin_actions``), over HTTP.

The same for every action: nobody else gets in, the change and its entry in the audit
log come together or not at all, and both hold under concurrency.
"""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.routes.admin import router
from app.core.config import MAX_REVIEW_QUOTA, Settings
from app.core.money import TokenUsage
from app.main import create_app
from app.repositories import admin_changes, audit_log
from app.repositories.context import AdminContext
from app.services.admin_actions import (
    AdminActions,
    NotForSandboxError,
    Switch,
)
from app.services.budget import Closed, UnsavedAnswers
from app.services.budget_settle import BudgetSettler
from app.services.consents import RequestRecord
from support.accounts import SessionFactory
from support.authz import (
    ALICE_GITHUB_ID,
    NO_SUCH_ID,
    Api,
    TwoTenants,
    build_api,
    two_tenants,
    without_request_id,
)
from support.budget import (
    WORST_CASE,
    book,
    insert_periods,
    insert_price,
    insert_reservation,
    set_state,
)
from support.database import downgrade_test_database, upgrade_test_database
from support.installations import ACCOUNT_ID, INSTALLATION_ID, REPO_A, switch_on

SettingsFactory = Callable[..., Settings]

ADMIN = "/api/v1/admin"
MODEL = "gpt-6-luna"
REQUEST = RequestRecord(method="PUT", route="/x", request_id="request-0001")
PLAIN_404 = {"error": {"code": "not_found", "message": "Not Found"}}


@dataclass(frozen=True)
class Action:
    """One action, with a body that changes something at the start of a test."""

    method: str
    path: str
    body: Any
    recorded: str
    values: tuple[str, str]
    target: str | None = None
    # SQL that has to run first.
    before: tuple[str, ...] = field(default=())


AI_ON = "UPDATE app_settings SET ai_enabled = true"
STOP = "UPDATE app_settings SET ai_emergency_stop = true"

ACTIONS = [
    Action(
        "PUT",
        "/switches/ai",
        {"on": False},
        "admin.ai_switch.changed",
        ("on", "off"),
        before=(AI_ON,),
    ),
    Action(
        "PUT",
        "/switches/sandbox",
        {"on": True},
        "admin.sandbox_switch.changed",
        ("off", "on"),
    ),
    Action(
        "PUT",
        "/switches/signups",
        {"on": False},
        "admin.signups_switch.changed",
        ("on", "off"),
    ),
    Action(
        "POST", "/emergency-stop", None, "admin.emergency_stop.changed", ("off", "on")
    ),
    Action(
        "PUT",
        "/budget/day",
        {"limit_usd": "0.2"},
        "admin.day_limit.changed",
        ("0.40000000", "0.20000000"),
    ),
    Action(
        "PUT",
        "/budget/month",
        {"limit_usd": "1"},
        "admin.month_limit.changed",
        ("4.00000000", "1.00000000"),
    ),
    Action(
        "PUT",
        f"/accounts/{ACCOUNT_ID}/budget",
        {"limit_usd": "0.00000001"},
        "admin.account_limit.changed",
        ("0.50000000", "0.00000001"),
        "github_account",
    ),
    Action(
        "PUT",
        f"/accounts/{ACCOUNT_ID}/quota",
        {"reviews_per_day": 0, "reviews_per_month": 10_000},
        "admin.quota.changed",
        ("10/30", "0/10000"),
        "github_account",
    ),
    Action(
        "PUT",
        "/repositories/{repo_a}/sandbox-approval",
        {"approved": False},
        "admin.sandbox_approval.changed",
        ("on", "off"),
        "repository",
        before=("UPDATE repositories SET sandbox_approved = true",),
    ),
]
IDS = [action.path for action in ACTIONS]
# The stop takes the time of the one that is on, so it has tests of its own.
LIFT = "/emergency-stop/lift"


@dataclass
class Scene:
    t: TwoTenants
    api: Api

    async def sql(self, statement: str, **values: Any) -> None:
        await self.t.world.execute(statement, **values)

    async def one(self, statement: str, **values: Any) -> Any:
        async with self.t.world.factory() as session:
            return (await session.execute(text(statement), values)).one()

    async def send(
        self, method: str, path: str, body: Any = None, *, raw: str | None = None
    ) -> httpx.Response:
        """As Alice, the administrator."""
        address = ADMIN + path.format(repo_a=self.t.repo_a)
        async with self.api.browser(self.t.alice) as browser:
            return await browser.request(
                method,
                address,
                headers=self.api.csrf(self.t.alice),
                content=raw if raw is not None else json.dumps(body),
            )

    async def do(self, action: Action) -> httpx.Response:
        return await self.send(action.method, action.path, action.body)

    async def prepare(self, action: Action) -> None:
        for statement in action.before:
            await self.sql(statement)

    async def changes(self) -> list[dict[str, Any]]:
        """The entries about changes. (Each request has one of its own.)"""
        async with self.t.world.factory() as session:
            found = await session.execute(
                text("SELECT * FROM audit_log WHERE new_value IS NOT NULL ORDER BY id")
            )
            return [dict(row) for row in found.mappings()]

    async def attempts(self) -> int:
        row = await self.one(
            "SELECT count(*) AS n FROM audit_log WHERE new_value IS NULL"
        )
        return int(row.n)

    async def state(self) -> list[Any]:
        """Everything an action could change."""
        async with self.t.world.factory() as session:
            return [
                [
                    tuple(row)
                    for row in await session.execute(
                        text(f"SELECT * FROM {table} ORDER BY 1")  # noqa: S608
                    )
                ]
                for table in (
                    "app_settings",
                    "budget_periods",
                    "account_quotas",
                    "repositories",
                )
            ]

    async def admin(self) -> AdminContext:
        return await self.t.world.admins(ALICE_GITHUB_ID).authorize(
            self.t.alice,
            action="admin.test.read",
            method="GET",
            route="/x",
            request_id="request-0001",
        )

    def actions(self, **options: Any) -> AdminActions:
        return AdminActions(
            self.t.world.factory,
            self.api.app.state.settings,
            text_version=options.get("text_version", "v1"),
        )

    async def ready_for_ai(self, **price: Any) -> None:
        async with self.t.world.factory() as session, session.begin():
            await insert_price(session, **{"model": MODEL, **price})


async def _scene(factory: SessionFactory, settings: Settings) -> Scene:
    t = await two_tenants(factory)
    api = build_api(create_app(settings), t.world, ALICE_GITHUB_ID)
    api.app.state.session_factory = factory
    return Scene(t, api)


@pytest.fixture
async def s(session_factory: SessionFactory, make_settings: SettingsFactory) -> Scene:
    return await _scene(session_factory, make_settings())


@pytest.fixture
async def live(
    committing_sessions: SessionFactory, make_settings: SettingsFactory
) -> Scene:
    """The same, with transactions that really commit."""
    return await _scene(committing_sessions, make_settings())


# --- The same for every action --------------------------------------------------------


def test_every_changing_route_is_tested_here() -> None:
    tested = {
        (
            one.method,
            one.path.replace(f"{ACCOUNT_ID}", "{account_id}").replace(
                "{repo_a}", "{repository_id}"
            ),
        )
        for one in ACTIONS
    } | {("POST", LIFT)}

    served = {
        (method, route.path.removeprefix("/admin"))  # type: ignore[attr-defined]
        for route in router.routes
        if "{rest:path}" not in route.path  # type: ignore[attr-defined]
        for method in route.methods - {"GET"}  # type: ignore[attr-defined]
    }
    assert served == tested


@pytest.mark.parametrize("action", ACTIONS, ids=IDS)
async def test_a_change_and_its_entry(s: Scene, action: Action) -> None:
    await s.prepare(action)

    answer = await s.do(action)

    assert answer.status_code == 200, answer.text
    assert answer.headers["cache-control"] == "no-store"
    (entry,) = await s.changes()
    target_id = {
        None: None,
        "github_account": ACCOUNT_ID,
        "repository": s.t.repo_a,
    }[action.target]
    assert entry["action"] == action.recorded
    assert (entry["old_value"], entry["new_value"]) == action.values
    assert (entry["target_type"], entry["target_id"]) == (action.target, target_id)
    assert entry["actor_github_user_id"] == ALICE_GITHUB_ID
    assert entry["method"] == action.method
    # The request has its own entry, with the same id.
    attempt = await s.one("SELECT * FROM audit_log WHERE new_value IS NULL")
    assert attempt.request_id == entry["request_id"]
    assert attempt.route == entry["route"]
    assert str(ACCOUNT_ID) not in entry["route"]


@pytest.mark.parametrize("action", ACTIONS, ids=IDS)
async def test_the_same_again_is_no_change(s: Scene, action: Action) -> None:
    await s.prepare(action)
    await s.do(action)
    before = await s.state()

    answer = await s.do(action)

    assert answer.status_code == 200
    assert await s.state() == before
    assert len(await s.changes()) == 1
    assert await s.attempts() == 2


@pytest.mark.parametrize("action", ACTIONS, ids=IDS)
async def test_without_an_entry_there_is_no_change(
    live: Scene, action: Action, monkeypatch: pytest.MonkeyPatch
) -> None:
    await live.prepare(action)
    before = await live.state()
    real = audit_log.add_entry

    async def only_attempts(*args: Any, **values: Any) -> int:
        if values.get("new_value") is not None:
            raise RuntimeError("the entry cannot be written")
        return await real(*args, **values)

    monkeypatch.setattr(audit_log, "add_entry", only_attempts)
    answer = await live.do(action)

    assert answer.status_code == 500
    assert await live.state() == before
    assert await live.changes() == []


@pytest.mark.parametrize("raw", ["", "{", "[]", "null", '{"on": true, "x": 1}', "\x00"])
@pytest.mark.parametrize(
    ("method", "path"),
    [(a.method, a.path) for a in ACTIONS if a.body is not None] + [("POST", LIFT)],
)
async def test_a_bad_body_is_told_to_administrators_only(
    s: Scene, method: str, path: str, raw: str
) -> None:
    before = await s.state()
    address = ADMIN + path.format(repo_a=s.t.repo_a)
    async with s.api.browser() as nobody, s.api.browser(s.t.bob) as bob:
        headers = s.api.csrf(s.t.bob)
        others = [
            await who.request(method, address, headers=headers, content=raw)
            for who in (nobody, bob)
        ]
    for answer in others:
        # Not 422: that would say that the address exists.
        assert answer.status_code == 404
        assert without_request_id(answer.json()) == PLAIN_404
    assert await s.attempts() == 0

    assert (await s.send(method, path, raw=raw)).status_code == 422
    assert await s.state() == before
    assert await s.changes() == []


@pytest.mark.parametrize("action", ACTIONS, ids=IDS)
async def test_nobody_else_changes_anything(s: Scene, action: Action) -> None:
    await s.prepare(action)
    before = await s.state()
    address = ADMIN + action.path.format(repo_a=s.t.repo_a)

    async with (
        s.api.browser() as nobody,
        s.api.browser(s.t.bob) as bob,
        s.api.browser(s.t.alice) as alice,
    ):
        refused = [
            await nobody.request(action.method, address, json=action.body),
            await bob.request(
                action.method, address, json=action.body, headers=s.api.csrf(s.t.bob)
            ),
        ]
        # The administrator, but from another site.
        unproven = await alice.request(action.method, address, json=action.body)

    for answer in refused:
        assert answer.status_code == 404
        assert without_request_id(answer.json()) == PLAIN_404
    assert unproven.status_code == 403
    assert await s.state() == before
    assert await s.attempts() == 0
    assert await s.changes() == []


async def test_the_audit_log_shows_the_values(s: Scene) -> None:
    await s.do(ACTIONS[4])

    answer = await s.send("GET", "/audit-log")

    assert [(e["old_value"], e["new_value"]) for e in answer.json()["entries"]] == [
        (None, None),
        ("0.40000000", "0.20000000"),
        (None, None),
    ]


# --- AI on and off --------------------------------------------------------------------


async def test_ai_on_with_everything_it_needs(s: Scene) -> None:
    await s.ready_for_ai()

    answer = await s.send("PUT", "/switches/ai", {"on": True})

    assert answer.status_code == 200
    assert answer.json()["ai_enabled"] is True
    # Nobody switches this from here.
    assert answer.json()["openai_live"] is False
    (entry,) = await s.changes()
    assert (entry["old_value"], entry["new_value"]) == ("off", "on")


async def _refused(s: Scene, code: str) -> None:
    answer = await s.send("PUT", "/switches/ai", {"on": True})

    assert answer.status_code == 409
    assert answer.json()["error"]["code"] == code
    assert not (await s.one("SELECT ai_enabled FROM app_settings")).ai_enabled
    assert await s.changes() == []


async def test_no_ai_without_a_price(s: Scene) -> None:
    await _refused(s, "no_price")


async def test_no_ai_with_a_price_for_shorter_calls(s: Scene) -> None:
    await s.ready_for_ai(max_input=11_999)
    await _refused(s, "no_price")


async def test_no_ai_during_an_emergency_stop(s: Scene) -> None:
    await s.ready_for_ai()
    await s.sql(STOP)
    await _refused(s, "emergency_stop")


@pytest.mark.parametrize("period", ["day", "month"])
async def test_no_ai_when_the_budget_is_used_up(s: Scene, period: str) -> None:
    async with s.t.world.factory() as session, session.begin():
        price = await insert_price(session, model=MODEL)
        periods = await insert_periods(session)
        await insert_reservation(session, price, periods)
        await book(session, periods)
        # All that is left of this one is set aside already.
        await session.execute(
            text("UPDATE budget_periods SET limit_usd = :all WHERE period = :period"),
            {"all": WORST_CASE, "period": period},
        )
    await _refused(s, "budget_used_up")


async def test_off_needs_no_price_and_no_redis(s: Scene) -> None:
    class Down:
        """Whatever is asked of it: no connection."""

        def __getattr__(self, name: str) -> Any:
            async def down(*_: Any, **__: Any) -> Any:
                raise RedisConnectionError("down")

            return down

    s.api.app.state.redis = Down()
    await s.sql(AI_ON)
    await s.sql("UPDATE app_settings SET sandbox_enabled = true")

    for path, body in (
        ("/switches/ai", {"on": False}),
        ("/switches/sandbox", {"on": False}),
        ("/switches/signups", {"on": False}),
        ("/emergency-stop", None),
    ):
        method = "PUT" if body else "POST"
        assert (await s.send(method, path, body)).status_code == 200, path

    row = await s.one("SELECT * FROM app_settings")
    assert (row.ai_enabled, row.sandbox_enabled, row.signups_enabled) == (
        False,
        False,
        False,
    )
    assert row.ai_emergency_stop is True
    assert len(await s.changes()) == 4


@pytest.mark.parametrize("action", ACTIONS[:4], ids=IDS[:4])
async def test_without_the_row_of_switches_nothing_is_changed(
    s: Scene, action: Action, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def missing(*_: Any) -> None:
        return None

    # The database keeps the row. Should it be gone all the same, nothing is on.
    monkeypatch.setattr(admin_changes, "hold_switches", missing)

    assert (await s.do(action)).status_code == 503
    assert await s.changes() == []


# --- The emergency stop ---------------------------------------------------------------


async def test_a_stop_keeps_its_time_and_reason(s: Scene) -> None:
    first = (await s.send("POST", "/emergency-stop")).json()["emergency_stop"]
    again = (await s.send("POST", "/emergency-stop")).json()["emergency_stop"]

    assert first["on"] is True
    assert first["reason"] == "switched on by an administrator"
    assert again == first


async def test_lifting_the_stop_that_was_shown(s: Scene) -> None:
    shown = (await s.send("POST", "/emergency-stop")).json()["emergency_stop"]

    answer = await s.send("POST", LIFT, {"stopped_at": shown["stopped_at"]})

    assert answer.status_code == 200
    assert answer.json()["emergency_stop"] == {
        "on": False,
        "stopped_at": None,
        "reason": None,
    }
    # Lifting starts nothing.
    assert answer.json()["ai_enabled"] is False
    assert [(e["old_value"], e["new_value"]) for e in await s.changes()] == [
        ("off", "on"),
        ("on", "off"),
    ]


@pytest.mark.parametrize("stopped", [True, False])
async def test_another_stop_than_the_one_shown_stays(s: Scene, stopped: bool) -> None:
    if stopped:
        await s.sql(STOP)
    before = await s.state()

    answer = await s.send("POST", LIFT, {"stopped_at": "2026-01-01T00:00:00Z"})

    assert answer.status_code == 409
    assert answer.json()["error"]["code"] == "stop_changed"
    assert await s.state() == before
    assert await s.changes() == []


async def test_lifting_a_stop_does_not_lift_an_overrun_nobody_saw(live: Scene) -> None:
    async with live.t.world.factory() as session, session.begin():
        price = await insert_price(session, model=MODEL)
        periods = await insert_periods(session)
        made = await insert_reservation(session, price, periods)
        await set_state(session, made, "dispatched")
        await book(session, periods)
    shown = (await live.send("POST", "/emergency-stop")).json()["emergency_stop"]
    settler = BudgetSettler(live.t.world.factory, unsaved=UnsavedAnswers())
    usage = TokenUsage(
        input_tokens=1_001,
        cached_input_tokens=0,
        cache_write_tokens=0,
        output_tokens=1_000,
    )
    assert await settler.settle(made, usage) is Closed.SETTLED_ABOVE_RESERVATION

    lifted = await live.send("POST", LIFT, {"stopped_at": shown["stopped_at"]})

    assert lifted.status_code == 409
    assert lifted.json()["error"]["code"] == "stop_changed"
    # It is shown now. Pressing the button again does not hide it.
    again = (await live.send("POST", "/emergency-stop")).json()["emergency_stop"]
    now = (await live.send("GET", "/settings")).json()["emergency_stop"]
    assert again == now
    assert now["reason"] == f"reservation {made} used more than was reserved"
    lifted = await live.send("POST", LIFT, {"stopped_at": now["stopped_at"]})
    assert lifted.status_code == 200
    assert lifted.json()["emergency_stop"]["on"] is False


@pytest.mark.parametrize("way", ["late_answer", "unusable"])
async def test_lifting_a_stop_does_not_lift_another_problem_nobody_saw(
    live: Scene, way: str
) -> None:
    async with live.t.world.factory() as session, session.begin():
        price = await insert_price(session, model=MODEL)
        periods = await insert_periods(session)
        made = await insert_reservation(session, price, periods)
        await set_state(session, made, "released")
        await book(session, periods)
    shown = (await live.send("POST", "/emergency-stop")).json()["emergency_stop"]
    settler = BudgetSettler(live.t.world.factory, unsaved=UnsavedAnswers())
    if way == "unusable":
        await settler.charge_unusable_usage(made)
    else:
        await settler.settle(made, TokenUsage(1, 0, 0, 0))

    lifted = await live.send("POST", LIFT, {"stopped_at": shown["stopped_at"]})

    assert lifted.status_code == 409
    assert lifted.json()["error"]["code"] == "stop_changed"
    again = (await live.send("POST", "/emergency-stop")).json()["emergency_stop"]
    assert f"reservation {made}" in again["reason"]
    assert again == (await live.send("GET", "/settings")).json()["emergency_stop"]


async def test_a_stop_is_not_lifted_into_running_ai(s: Scene) -> None:
    await s.sql(AI_ON)
    shown = (await s.send("POST", "/emergency-stop")).json()["emergency_stop"]
    lift = {"stopped_at": shown["stopped_at"]}

    refused = await s.send("POST", LIFT, lift)
    await s.send("PUT", "/switches/ai", {"on": False})
    lifted = await s.send("POST", LIFT, lift)

    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "ai_still_on"
    assert lifted.status_code == 200


@pytest.mark.parametrize("value", ["2026-01-01T00:00:00", 1, None])
async def test_the_time_of_a_stop_has_a_time_zone(s: Scene, value: object) -> None:
    assert (await s.send("POST", LIFT, {"stopped_at": value})).status_code == 422


# --- Limits and quotas ----------------------------------------------------------------

LIMITS = ["/budget/day", "/budget/month", f"/accounts/{ACCOUNT_ID}/budget"]


@pytest.mark.parametrize("path", LIMITS)
async def test_a_limit_is_never_raised(s: Scene, path: str) -> None:
    await s.send("PUT", path, {"limit_usd": "0.1"})
    before = await s.state()

    # Also not back to where it was.
    for amount in ("0.10000001", "0.4", "50"):
        answer = await s.send("PUT", path, {"limit_usd": amount})
        assert answer.status_code == 409
        assert answer.json()["error"]["code"] == "limit_only_lower"
    assert await s.state() == before
    assert len(await s.changes()) == 1


@pytest.mark.parametrize("path", LIMITS)
async def test_a_refused_first_limit_leaves_no_row(live: Scene, path: str) -> None:
    assert (await live.send("PUT", path, {"limit_usd": "5"})).status_code == 409
    assert (await live.one("SELECT count(*) AS n FROM budget_periods")).n == 0


@pytest.mark.parametrize("path", LIMITS)
@pytest.mark.parametrize(
    "amount",
    [
        "0",
        "0.0",
        "-1",
        "1e-3",
        "0.000000001",
        " 1",
        "1.",
        "",
        "NaN",
        "9999999",
        0.2,
        1,
        None,
    ],
)
async def test_an_amount_is_text_above_zero(
    s: Scene, path: str, amount: object
) -> None:
    before = await s.state()

    assert (await s.send("PUT", path, {"limit_usd": amount})).status_code == 422
    assert await s.state() == before


async def test_the_limits_are_those_of_today(s: Scene) -> None:
    answers = [
        (await s.send("PUT", path, {"limit_usd": "0.1"})).json() for path in LIMITS
    ]

    assert answers[1]["day"]["limit_usd"] == "0.10000000"
    assert answers[1]["month"]["limit_usd"] == "0.10000000"
    # What the next ones start with is not touched.
    assert answers[1]["defaults"]["day_usd"] == "0.40000000"
    assert answers[2]["budget_month"]["limit_usd"] == "0.10000000"
    row = await s.one(
        "SELECT count(*) AS n, count(*) FILTER (WHERE starts_on = CASE period "
        "WHEN 'day' THEN (now() AT TIME ZONE 'UTC')::date ELSE "
        "date_trunc('month', now() AT TIME ZONE 'UTC')::date END) AS now "
        "FROM budget_periods"
    )
    assert (row.n, row.now) == (3, 3)


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (f"/accounts/{NO_SUCH_ID}/budget", {"limit_usd": "0.1"}),
        (
            f"/accounts/{NO_SUCH_ID}/quota",
            {"reviews_per_day": 1, "reviews_per_month": 1},
        ),
        (f"/repositories/{NO_SUCH_ID}/sandbox-approval", {"approved": True}),
        (f"/repositories/{NO_SUCH_ID}/sandbox-approval", {"approved": False}),
    ],
)
async def test_what_does_not_exist_is_404(s: Scene, path: str, body: Any) -> None:
    before = await s.state()

    assert (await s.send("PUT", path, body)).status_code == 404
    assert await s.state() == before
    assert await s.changes() == []


@pytest.mark.parametrize(
    ("day", "month"),
    [(2, 1), (-1, 1), (1, MAX_REVIEW_QUOTA + 1), (True, 1), ("1", 1), (1.5, 2)],
)
async def test_a_quota_out_of_range_is_refused(
    s: Scene, day: object, month: object
) -> None:
    path = f"/accounts/{ACCOUNT_ID}/quota"
    body = {"reviews_per_day": day, "reviews_per_month": month}

    assert (await s.send("PUT", path, body)).status_code == 422
    assert (await s.one("SELECT count(*) AS n FROM account_quotas")).n == 0


async def test_the_service_checks_a_quota_itself(s: Scene) -> None:
    with pytest.raises(ValueError, match="quota"):
        await s.actions().set_quota(
            await s.admin(), REQUEST, ACCOUNT_ID, per_day=2, per_month=1
        )


async def test_the_default_can_be_fixed_as_a_quota(s: Scene) -> None:
    body = {"reviews_per_day": 10, "reviews_per_month": 30}

    answer = await s.send("PUT", f"/accounts/{ACCOUNT_ID}/quota", body)

    assert answer.json()["quota"] == {**body, "is_default": False}
    (entry,) = await s.changes()
    assert (entry["old_value"], entry["new_value"]) == ("10/30", "10/30")


# --- The sandbox approval -------------------------------------------------------------

APPROVAL = "/repositories/{repo_a}/sandbox-approval"


async def _reviewed(s: Scene) -> None:
    """Consent and switch on, not approved yet."""
    await switch_on(s.t.world.factory, REPO_A)
    await s.sql("UPDATE repositories SET sandbox_approved = false")


async def _approved(s: Scene) -> bool:
    row = await s.one(
        "SELECT sandbox_approved FROM repositories WHERE id = :id", id=s.t.repo_a
    )
    return bool(row.sandbox_approved)


async def test_a_private_reviewed_repository_is_approved(s: Scene) -> None:
    await _reviewed(s)

    answer = await s.send("PUT", APPROVAL, {"approved": True})

    assert answer.status_code == 200
    assert answer.json() == {"repository_id": s.t.repo_a, "sandbox_approved": True}
    assert await _approved(s)
    (entry,) = await s.changes()
    assert (entry["old_value"], entry["new_value"]) == ("off", "on")
    # Only this one.
    assert (
        await s.one("SELECT count(*) AS n FROM repositories WHERE sandbox_approved")
    ).n == 1


@pytest.mark.parametrize(
    "missing",
    [
        "UPDATE repositories SET private = false",
        "UPDATE repositories SET reviews_enabled = false",
        "UPDATE repositories SET reviews_enabled = false, removed_at = now()",
        "UPDATE installations SET suspended_at = now()",
        "UPDATE installations SET uninstalled_at = now()",
    ],
)
async def test_every_condition_of_an_approval_counts(s: Scene, missing: str) -> None:
    await _reviewed(s)
    await s.sql(missing)

    answer = await s.send("PUT", APPROVAL, {"approved": True})

    assert answer.status_code == 409
    assert answer.json()["error"]["code"] == "not_for_sandbox"
    assert not await _approved(s)
    assert await s.changes() == []


async def test_a_consent_for_an_older_text_is_none(s: Scene) -> None:
    await _reviewed(s)

    with pytest.raises(NotForSandboxError):
        await s.actions(text_version="v2").set_approval(
            await s.admin(), REQUEST, s.t.repo_a, approved=True
        )


async def test_withdrawing_has_no_conditions(s: Scene) -> None:
    await _reviewed(s)
    await s.sql(
        "UPDATE repositories SET sandbox_approved = true, private = false, "
        "reviews_enabled = false"
    )
    await s.sql("UPDATE installations SET suspended_at = now()")

    assert (await s.send("PUT", APPROVAL, {"approved": False})).status_code == 200
    assert not await _approved(s)


@pytest.mark.parametrize(
    "lock",
    [
        "SELECT 1 FROM installations WHERE github_installation_id = :i FOR UPDATE",
        "SELECT 1 FROM repositories WHERE github_repository_id = :r FOR UPDATE",
    ],
)
async def test_no_approval_while_an_event_changes_the_repository(
    live: Scene, lock: str
) -> None:
    await _reviewed(live)
    values = {"i": INSTALLATION_ID} if ":i " in lock else {"r": REPO_A}

    async with live.t.world.factory() as event, event.begin():
        await event.execute(text(lock), values)
        answer = await asyncio.wait_for(
            live.send("PUT", APPROVAL, {"approved": True}), timeout=10
        )

    assert answer.status_code == 409
    assert answer.json()["error"]["code"] == "repository_busy"
    assert not await _approved(live)


# --- At the same time -----------------------------------------------------------------


async def test_two_limits_at_once_leave_the_lower_one(live: Scene) -> None:
    amounts = ["0.35", "0.3", "0.25", "0.2", "0.15"]

    answers = await asyncio.gather(
        *(live.send("PUT", "/budget/day", {"limit_usd": a}) for a in amounts)
    )

    assert {a.status_code for a in answers} <= {200, 409}
    row = await live.one("SELECT limit_usd FROM budget_periods")
    assert row.limit_usd == Decimal("0.15")
    _unbroken(await live.changes(), "0.40000000", "0.15000000")


async def test_quotas_at_once_each_see_the_one_before(live: Scene) -> None:
    answers = await asyncio.gather(
        *(
            live.send(
                "PUT",
                f"/accounts/{ACCOUNT_ID}/quota",
                {"reviews_per_day": n, "reviews_per_month": n},
            )
            for n in range(1, 6)
        )
    )

    assert [a.status_code for a in answers] == [200] * 5
    row = await live.one("SELECT reviews_per_day AS n FROM account_quotas")
    changes = await live.changes()
    assert len(changes) == 5
    _unbroken(changes, "10/30", f"{row.n}/{row.n}")


async def test_one_switch_at_once_is_one_change(live: Scene) -> None:
    answers = await asyncio.gather(
        *(live.send("PUT", "/switches/sandbox", {"on": True}) for _ in range(5))
    )

    assert [a.status_code for a in answers] == [200] * 5
    assert len(await live.changes()) == 1
    assert await live.attempts() == 5


async def test_ai_is_not_switched_on_past_a_stop(live: Scene) -> None:
    await live.ready_for_ai()

    async with live.t.world.factory() as other, other.begin():
        await other.execute(text(STOP))
        # It waits for the row, then sees the stop.
        switching = asyncio.create_task(live.send("PUT", "/switches/ai", {"on": True}))
        await asyncio.sleep(0.3)
        assert not switching.done()
    answer = await asyncio.wait_for(switching, timeout=10)

    assert answer.json()["error"]["code"] == "emergency_stop"
    assert await live.changes() == []


def _unbroken(changes: list[dict[str, Any]], first: str, last: str) -> None:
    """Every old value is the new value of the change before."""
    chain = {e["old_value"]: e["new_value"] for e in changes}
    assert len(chain) == len(changes)
    value = first
    for _ in changes:
        value = chain.pop(value)
    assert value == last


# --- What the database itself insists on (0017) ---------------------------------------

INSERT = (
    "INSERT INTO audit_log (actor_user_id, actor_github_user_id, action, method, "
    "route, request_id, occurred_at, old_value, new_value) VALUES (1, 1, 'a.b', "
    "'PUT', '/x', 'request-0001', now(), :old, :new)"
)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("on", None),
        (None, "on"),
        ("on", "a-login"),
        ("on", "off\n"),
        ("0.4", "0.3"),
        ("1/2/3", "on"),
        ("", ""),
    ],
)
async def test_only_the_fixed_forms_are_stored(
    s: Scene, old: str | None, new: str | None
) -> None:
    with pytest.raises(IntegrityError, match="values_"):
        await s.sql(INSERT, old=old, new=new)


@pytest.mark.parametrize("column", ["old_value", "new_value"])
async def test_a_value_is_never_changed(s: Scene, column: str) -> None:
    await s.sql(INSERT, old="on", new="off")

    with pytest.raises(DBAPIError, match="audit_log"):
        await s.sql(f"UPDATE audit_log SET {column} = 'on'")  # noqa: S608


async def test_the_way_down_is_closed_while_there_are_values(
    db_engine: AsyncEngine, live: Scene
) -> None:
    await live.sql(INSERT, old=None, new=None)

    async def columns() -> set[str]:
        async with db_engine.connect() as connection:
            found = await connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'audit_log'"
                )
            )
            return set(found.scalars())

    after = await columns()
    await downgrade_test_database(db_engine, "0016")
    try:
        before = await columns()
    finally:
        await upgrade_test_database(db_engine)
    assert after - before == {"old_value", "new_value"}
    assert await columns() == after
    # A row from before is still there, and has none.
    assert await live.changes() == []
    assert await live.attempts() == 1

    await live.sql(INSERT, old="on", new="off")
    function = await _overrun_function(db_engine)
    with pytest.raises(IntegrityError, match="0017 has to stay"):
        await downgrade_test_database(db_engine, "0016")
    assert await columns() == after
    assert await _overrun_function(db_engine) == function
    assert len(await live.changes()) == 1


async def _overrun_function(db_engine: AsyncEngine) -> str:
    async with db_engine.connect() as connection:
        found = await connection.execute(
            text("SELECT prosrc FROM pg_proc WHERE proname = :name"),
            {"name": "budget_reservations_overrun"},
        )
        return str(found.scalar_one())


async def test_the_way_down_brings_the_old_overrun_function_back(
    db_engine: AsyncEngine, live: Scene
) -> None:
    new = await _overrun_function(db_engine)
    try:
        await downgrade_test_database(db_engine, "0016")
        back = await _overrun_function(db_engine)
        await downgrade_test_database(db_engine, "0011")
        await upgrade_test_database(db_engine, "0012")
        assert back == await _overrun_function(db_engine) != new
    finally:
        await upgrade_test_database(db_engine)
    assert await _overrun_function(db_engine) == new


async def test_the_switches_are_columns_that_exist(s: Scene) -> None:
    row = await s.one("SELECT * FROM app_settings")
    for switch in Switch:
        # Only new people are welcome from the start.
        assert getattr(row, switch.value) is (switch is Switch.SIGNUPS)
    async with s.t.world.factory() as session:
        state = await admin_changes.hold_switches(session, await s.admin())
    assert state is not None
    assert not isinstance(state.stopped_at, datetime)
