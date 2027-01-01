"""``GET /api/v1/usage`` through the real application and PostgreSQL.

The installation 4242 belongs to the account of ALICE, except where a test says
otherwise. BOB has nothing of his own.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.main import create_app
from app.services.review_quota import QuotaDefaults
from app.services.sessions import SignedInUser
from support.accounts import SessionFactory
from support.authz import Api, build_api
from support.installations import INSTALLATION_ID
from support.runs import PLENTY, RunScene, run_scene

SettingsFactory = Callable[..., Settings]

URL = "/api/v1/usage"
NOW = datetime(2026, 12, 15, 12, 30, tzinfo=UTC)
NOTHING_YET = {
    "reviews_today": 0,
    "reviews_per_day": 10,
    "reviews_this_month": 0,
    "reviews_per_month": 30,
    "spent_usd": "0",
    "reserved_usd": "0",
    "limit_usd": "0.50000000",
    "day_ends_at": "2026-12-16T00:00:00Z",
    "month_ends_at": "2027-01-01T00:00:00Z",
}


@pytest.fixture
async def s(session_factory: SessionFactory) -> RunScene:
    scene = await run_scene(session_factory)
    await scene.sql(
        "UPDATE installations SET account_id = :account "
        "WHERE github_installation_id = :installation",
        account=scene.t.alice.github_user_id,
        installation=INSTALLATION_ID,
    )
    scene.t.world.clock.now = NOW
    return scene


@pytest.fixture
def api(make_settings: SettingsFactory, s: RunScene) -> Api:
    return build_api(create_app(make_settings()), s.t.world)


async def get(api: Api, user: SignedInUser | None, **params: Any) -> httpx.Response:
    async with api.browser(user) as browser:
        return await browser.get(URL, params=params)


async def told(api: Api, user: SignedInUser, **params: Any) -> Any:
    answer = await get(api, user, **params)
    assert answer.status_code == 200, answer.text
    assert answer.headers["cache-control"] == "no-store"
    body = answer.json()
    assert body.pop("account_login") == user.login
    return body


async def reviewed_at(
    s: RunScene, moment: str, *, number: int, blocked: bool = False
) -> None:
    quota = QuotaDefaults(0, 0) if blocked else PLENTY
    run_id = (await s.accept(number=number, defaults=quota)).run_id
    await s.sql(
        "UPDATE review_runs SET created_at = CAST(:at AS text)::timestamptz "
        "WHERE id = :id",
        at=moment,
        id=run_id,
    )


async def budget(s: RunScene, account: int, month: str) -> None:
    await s.sql(
        "INSERT INTO budget_periods (scope, period, starts_on, github_account_id, "
        "limit_usd) VALUES ('account', 'month', CAST(:month AS text)::date, :account, "
        "0.4)",
        month=month,
        account=account,
    )


async def test_without_any_use_the_defaults_are_told(api: Api, s: RunScene) -> None:
    assert await told(api, s.t.alice) == NOTHING_YET
    # Only looking opens no budget.
    async with s.t.world.factory() as session:
        found = await session.connection()
        rows = await found.exec_driver_sql("SELECT count(*) FROM budget_periods")
        assert rows.scalar_one() == 0


async def test_only_the_day_and_the_month_of_now_count(api: Api, s: RunScene) -> None:
    for number, moment in enumerate(
        [
            "2026-11-30T23:59:59Z",  # the month before
            "2026-12-01T00:00:00Z",
            "2026-12-14T23:59:59Z",
            "2026-12-15T00:00:00Z",  # today
            "2026-12-15T12:00:00Z",
        ],
        start=1,
    ):
        await reviewed_at(s, moment, number=number)
    await reviewed_at(s, "2026-12-15T12:10:00Z", number=6, blocked=True)

    used = await told(api, s.t.alice)

    assert (used["reviews_today"], used["reviews_this_month"]) == (2, 4)


async def test_a_quota_of_its_own_replaces_the_defaults(api: Api, s: RunScene) -> None:
    await s.sql(
        "INSERT INTO account_quotas (github_account_id, reviews_per_day, "
        "reviews_per_month) VALUES (:account, 0, 7)",
        account=s.t.alice.github_user_id,
    )
    used = await told(api, s.t.alice)
    assert (used["reviews_per_day"], used["reviews_per_month"]) == (0, 7)
    # It is nobody else's.
    assert await told(api, s.t.bob) == NOTHING_YET


async def test_the_money_is_of_this_month_and_of_the_own_account(
    api: Api, s: RunScene
) -> None:
    alice, bob = s.t.alice.github_user_id, s.t.bob.github_user_id
    await budget(s, alice, "2026-11-01")
    assert (await told(api, s.t.alice))["limit_usd"] == "0.50000000"
    await budget(s, bob, "2026-12-01")
    assert (await told(api, s.t.alice))["limit_usd"] == "0.50000000"

    await budget(s, alice, "2026-12-01")

    used = await told(api, s.t.alice)
    # The limit the month began with, not today's setting.
    assert used["limit_usd"] == "0.40000000"
    assert (used["spent_usd"], used["reserved_usd"]) == ("0.00000000", "0.00000000")


async def test_reading_a_repository_tells_nothing_about_its_owner(
    api: Api, s: RunScene
) -> None:
    """Also an administrator of every repository of an organisation is not told."""
    await reviewed_at(s, "2026-12-15T12:00:00Z", number=1)
    await s.sql(
        "UPDATE installations SET account_id = 777000 "
        "WHERE github_installation_id = :installation",
        installation=INSTALLATION_ID,
    )
    await budget(s, 777000, "2026-12-01")
    assert await told(api, s.t.alice) == NOTHING_YET


async def test_nobody_can_ask_about_somebody_else(api: Api, s: RunScene) -> None:
    await reviewed_at(s, "2026-12-15T12:00:00Z", number=1)
    alice = s.t.alice
    for name in ("user_id", "github_account_id", "account", "login"):
        for value in (alice.user_id, alice.github_user_id, alice.login):
            assert await told(api, s.t.bob, **{name: value}) == NOTHING_YET


async def test_without_a_session_there_is_nothing(api: Api) -> None:
    assert (await get(api, None)).status_code == 401
