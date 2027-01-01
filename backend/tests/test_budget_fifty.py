"""Phase 4.4: fifty reservations at once against a budget that fits ten.

The gate before any real OpenAI call (4.6). Five workers, each with its own gate
and its own pool of ten connections, so the fifty compete in PostgreSQL and not
for a connection. A watcher reads the books of every COMMIT it can catch.
"""

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable
from decimal import Decimal
from typing import NamedTuple

import pytest
from sqlalchemy import text

from app.core.config import Settings
from app.core.database import create_engine, create_session_factory
from app.core.money import TokenUsage
from app.repositories.budgets import BudgetLimits
from app.services.budget import Closed, Dispatch, Refusal, Reserved, UnsavedAnswers
from app.services.budget_reserve import BudgetGate
from app.services.budget_settle import BudgetSettler
from support.accounts import SessionFactory
from support.budget import TEST_MODEL, insert_price
from support.database import TEST_DB_SETTINGS

pytestmark = pytest.mark.db

WORKERS = 5
CALLS = 50
FIT = 10
# 1,000 tokens in and 1,000 out at the test price.
WORST_CASE = Decimal("0.011")
BUDGET = FIT * WORST_CASE
PLENTY = Decimal(1_000)

_WHO_WAITS = """
SELECT count(*) FROM pg_stat_activity
WHERE datname = current_database() AND wait_event_type = 'Lock'
"""
_PERIODS = (
    "SELECT scope || '_' || period, spent_usd, reserved_usd, limit_usd"
    " FROM budget_periods"
)


class World(NamedTuple):
    workers: list[SessionFactory]
    watcher: SessionFactory
    # Of five different accounts.
    repositories: list[int]


@pytest.fixture
async def world(
    committing_sessions: SessionFactory, make_settings: Callable[..., Settings]
) -> AsyncIterator[World]:
    repositories = []
    async with committing_sessions() as session, session.begin():
        await insert_price(session)
        for n in range(1, WORKERS + 1):
            made = await session.execute(
                text(
                    "WITH i AS (INSERT INTO installations (github_installation_id,"
                    " account_id, account_login, account_type, repository_selection,"
                    " github_updated_at) VALUES (:n, :n, 'a', 'User', 'all', now())"
                    " RETURNING id) INSERT INTO repositories (github_repository_id,"
                    " installation_id, full_name, private, access_github_at,"
                    " access_received_at) SELECT :n, id, 'a/r', true, now(), now()"
                    " FROM i RETURNING id"
                ),
                {"n": n},
            )
            repositories.append(int(made.scalar_one()))
    engines = [create_engine(make_settings(**TEST_DB_SETTINGS)) for _ in range(WORKERS)]
    try:
        yield World(
            [create_session_factory(engine) for engine in engines],
            committing_sessions,
            repositories,
        )
    finally:
        for engine in engines:
            await engine.dispose()


def _gate(factory: SessionFactory, **limits: Decimal) -> BudgetGate:
    every = {"global_day": PLENTY, "global_month": PLENTY, "account_month": PLENTY}
    return BudgetGate(
        factory, limits=BudgetLimits(**(every | limits)), unsaved=UnsavedAnswers()
    )


async def _watch(factory: SessionFactory, seen: list[Decimal]) -> None:
    """No moment at which the books show more than the limit."""
    while True:
        async with factory() as session:
            for name, spent, reserved, limit in await session.execute(text(_PERIODS)):
                assert spent + reserved <= limit, name
                if limit == BUDGET:
                    seen.append(spent + reserved)
        await asyncio.sleep(0.002)


async def _fifty(
    world: World, gates: list[BudgetGate], *, one_account: bool
) -> list[Reserved | Refusal]:
    """All fifty wait behind one lock before the first may go on."""
    places = world.repositories[:1] * WORKERS if one_account else world.repositories
    async with world.watcher() as holding:
        # The books nobody has opened yet: whoever comes has to wait to create them.
        await holding.execute(text("LOCK TABLE budget_periods IN EXCLUSIVE MODE"))
        tasks = [
            asyncio.create_task(
                gates[n % WORKERS].reserve(
                    repository_id=places[n % WORKERS],
                    model=TEST_MODEL,
                    input_tokens=1_000,
                    max_output_tokens=1_000,
                )
            )
            for n in range(CALLS)
        ]
        async with asyncio.timeout(20):
            async with world.watcher() as looking:
                while (await looking.scalar(text(_WHO_WAITS))) != CALLS:
                    await looking.rollback()
                    await asyncio.sleep(0.01)
        await holding.rollback()
    async with asyncio.timeout(40):
        return await asyncio.gather(*tasks)


@pytest.mark.parametrize("limited", ["global_day", "global_month", "account_month"])
async def test_exactly_ten_of_fifty(world: World, limited: str) -> None:
    gates = [_gate(one, **{limited: BUDGET}) for one in world.workers]
    seen: list[Decimal] = []
    watching = asyncio.create_task(_watch(world.watcher, seen))

    answers = await _fifty(world, gates, one_account=limited == "account_month")

    # A failed assertion in the watcher would have ended it.
    assert not watching.done(), watching.exception()
    watching.cancel()
    assert Counter(type(answer).__name__ for answer in answers) == {
        "Reserved": FIT,
        "Refusal": CALLS - FIT,
    }
    assert {answer for answer in answers if isinstance(answer, Refusal)} == {
        Refusal(f"{limited}_exhausted")
    }
    async with world.watcher() as session:
        books = {
            name: (spent, reserved)
            for name, spent, reserved, limit in await session.execute(text(_PERIODS))
            if limit == BUDGET
        }
        rows = await session.scalar(text("SELECT count(*) FROM budget_reservations"))
    assert books == {limited: (0, BUDGET)}
    assert rows == FIT
    assert all(amount <= BUDGET for amount in seen)


async def test_what_the_ten_did_not_use_can_be_reserved_again(world: World) -> None:
    """Fifty at once, settle the ten for half the price, fifty more: five fit."""
    gates = [_gate(one, global_day=BUDGET) for one in world.workers]
    settler = BudgetSettler(world.watcher, unsaved=UnsavedAnswers())
    first = await _fifty(world, gates, one_account=False)
    ten = [answer for answer in first if isinstance(answer, Reserved)]
    assert len(ten) == FIT

    # All input written to the cache, the dearest kind ($3 per million, like the
    # worst case assumes), and $8 for output: 0.0015 + 0.004.
    half = TokenUsage(500, 0, 500, 500)

    async def finish(one: Reserved) -> Closed:
        assert await gates[0].dispatch(one.reservation_id) is Dispatch.GO
        return await settler.settle(one.reservation_id, half)

    assert await asyncio.gather(*map(finish, ten)) == [Closed.SETTLED] * FIT

    second = await _fifty(world, gates, one_account=False)
    assert sum(isinstance(answer, Reserved) for answer in second) == FIT // 2
    async with world.watcher() as session:
        spent, reserved = (
            await session.execute(
                text(
                    "SELECT spent_usd, reserved_usd FROM budget_periods"
                    " WHERE scope = 'global' AND period = 'day'"
                )
            )
        ).one()
    assert (spent, reserved) == (BUDGET / 2, BUDGET / 2)
