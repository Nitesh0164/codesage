"""Setting money aside for a call, and the permission to send it.

With sessions that really commit: these are rules about transactions. The
world is written with plain SQL. Where two things have to happen at once, the
test waits until PostgreSQL says that one is waiting for the other.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, NamedTuple

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from structlog.testing import capture_logs

from app.core.money import InvalidAmountError
from app.repositories import budget_reserve as queries
from app.repositories.budgets import BudgetLimits, OpenPeriods
from app.repositories.context import SystemContext
from app.repositories.review_runs import is_run_of
from app.services import budget_reserve as service
from app.services.budget import (
    RESERVATION_TTL,
    Dispatch,
    Refusal,
    Reserved,
    UnsavedAnswers,
)
from app.services.budget_reserve import BudgetGate
from support.accounts import SessionFactory
from support.budget import (
    ACCOUNT,
    TEST_MODEL,
    WORST_CASE,
    PeriodIds,
    book,
    insert_period,
    insert_periods,
    insert_price,
    insert_reservation,
    set_state,
)

UNIT = Decimal("0.00000001")
NOTHING = Decimal(0)
OTHER_ACCOUNT = ACCOUNT + 1
PLENTY = Decimal(1)
_PRESS_STOP = "UPDATE app_settings SET ai_emergency_stop = true"
_SCOPES = ("global_month", "global_day", "account_month")
_EXHAUSTED = {
    "global_month": Refusal.GLOBAL_MONTH,
    "global_day": Refusal.GLOBAL_DAY,
    "account_month": Refusal.ACCOUNT_MONTH,
}


# --- The world ----------------------------------------------------------------------


async def _execute(factory: SessionFactory, statement: str, **values: Any) -> None:
    async with factory() as session, session.begin():
        await session.execute(text(statement), values)


async def _installation(factory: SessionFactory, github_id: int, account: int) -> int:
    async with factory() as session, session.begin():
        made = await session.execute(
            text(
                "INSERT INTO installations (github_installation_id, account_id, "
                "account_login, account_type, repository_selection, "
                "github_updated_at) VALUES (:github_id, :account, 'login-marker', "
                "'User', 'all', now()) RETURNING id"
            ),
            {"github_id": github_id, "account": account},
        )
        return int(made.scalar_one())


async def _repository(
    factory: SessionFactory, github_id: int, installation_id: int
) -> int:
    async with factory() as session, session.begin():
        made = await session.execute(
            text(
                "INSERT INTO repositories (github_repository_id, installation_id, "
                "full_name, private, access_github_at, access_received_at) VALUES "
                "(:github_id, :installation, 'name-marker/x', true, now(), now()) "
                "RETURNING id"
            ),
            {"github_id": github_id, "installation": installation_id},
        )
        return int(made.scalar_one())


async def _run(factory: SessionFactory, repository_id: int) -> int:
    async with factory() as session, session.begin():
        made = await session.execute(
            text(
                "INSERT INTO review_runs (repository_id, installation_id, "
                "delivery_id, pull_request_number, status, event_received_at) "
                "SELECT id, installation_id, 'delivery-' || id, 1, "
                "'skipped_no_consent', now() FROM repositories WHERE id = :id "
                "RETURNING id"
            ),
            {"id": repository_id},
        )
        return int(made.scalar_one())


class World(NamedTuple):
    factory: SessionFactory
    price: int
    installation: int
    # One account has two repositories, the other one has one.
    repository: int
    sibling: int
    other_installation: int
    stranger: int


@pytest.fixture
async def world(committing_sessions: SessionFactory) -> World:
    async with committing_sessions() as session, session.begin():
        price = await insert_price(session)
    installation = await _installation(committing_sessions, 4242, ACCOUNT)
    other = await _installation(committing_sessions, 5151, OTHER_ACCOUNT)
    return World(
        factory=committing_sessions,
        price=price,
        installation=installation,
        repository=await _repository(committing_sessions, 701, installation),
        sibling=await _repository(committing_sessions, 702, installation),
        other_installation=other,
        stranger=await _repository(committing_sessions, 703, other),
    )


def _gate(world: World, **limits: Decimal) -> BudgetGate:
    every = {"global_day": PLENTY, "global_month": PLENTY, "account_month": PLENTY}
    return BudgetGate(
        world.factory,
        limits=BudgetLimits(**{**every, **limits}),
        unsaved=UnsavedAnswers(),
    )


async def _reserve(
    gate: BudgetGate, repository_id: int, **changes: Any
) -> Reserved | Refusal:
    """1,000 tokens in and 1,000 out: ``WORST_CASE``."""
    call = {
        "model": TEST_MODEL,
        "input_tokens": 1_000,
        "max_output_tokens": 1_000,
        **changes,
    }
    return await gate.reserve(repository_id=repository_id, **call)


async def _reserved(gate: BudgetGate, repository_id: int, **changes: Any) -> Reserved:
    answer = await _reserve(gate, repository_id, **changes)
    assert isinstance(answer, Reserved), answer
    return answer


async def _rows(factory: SessionFactory, statement: str, **values: Any) -> list[Any]:
    async with factory() as session:
        return list((await session.execute(text(statement), values)).all())


async def _books(factory: SessionFactory) -> dict[str, tuple[Decimal, Decimal]]:
    """(reserved, spent) of every budget row. Empty: there is none."""
    rows = await _rows(factory, "SELECT * FROM budget_periods")
    return {
        f"{row.scope}_{row.period}"
        + (f"_{row.github_account_id}" if row.github_account_id else ""): (
            row.reserved_usd,
            row.spent_usd,
        )
        for row in rows
    }


def _everywhere(reserved: Decimal, spent: Decimal = NOTHING) -> dict[str, Any]:
    names = ("global_month", "global_day", f"account_month_{ACCOUNT}")
    return dict.fromkeys(names, (reserved, spent))


async def _reservations(factory: SessionFactory) -> list[Any]:
    return await _rows(factory, "SELECT * FROM budget_reservations ORDER BY id")


async def _statuses(factory: SessionFactory) -> list[str]:
    return [row.status for row in await _reservations(factory)]


# --- At the same time ---------------------------------------------------------------


async def _until_waiting(factory: SessionFactory, count: int = 1) -> None:
    """Returns when ``count`` connections wait for a lock."""
    for _ in range(400):
        found = await _rows(
            factory,
            "SELECT pid FROM pg_stat_activity WHERE datname = current_database() "
            "AND cardinality(pg_blocking_pids(pid)) > 0",
        )
        if len(found) >= count:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("nobody waited")


@asynccontextmanager
async def _holding(
    factory: SessionFactory, statement: str, **values: Any
) -> AsyncIterator[AsyncSession]:
    """A transaction that has done this and is still open. Commits at the end."""
    async with factory() as session, session.begin():
        await session.execute(text(statement), values)
        yield session


_HOLD_MONTH = (
    "SELECT id FROM budget_periods WHERE scope = 'global' AND period = 'month' "
    "FOR UPDATE"
)


@contextmanager
def _on(name: str, hook: Callable[..., None]) -> Iterator[None]:
    """Run ``hook`` at this moment of every transaction."""
    event.listen(Session, name, hook)
    try:
        yield
    finally:
        event.remove(Session, name, hook)


@contextmanager
def _counting_transactions() -> Iterator[list[int]]:
    begun: list[int] = []

    def count(session: Session, transaction: Any, connection: Any) -> None:
        begun.append(1)

    with _on("after_begin", count):
        yield begun


@contextmanager
def _refused_at_commit(message: str, code: str = "23514") -> Iterator[None]:
    def refuse(session: Session) -> None:
        session.execute(
            text(
                f"DO $$ BEGIN RAISE EXCEPTION '{message}' "
                f"USING ERRCODE = '{code}'; END $$"
            )
        )

    with _on("before_commit", refuse):
        yield


# --- What a reservation writes ------------------------------------------------------


async def test_the_worst_case_is_set_aside_in_all_three_budgets(world: World) -> None:
    before = datetime.now(UTC)
    run = await _run(world.factory, world.repository)
    answer = await _reserved(_gate(world), world.repository, review_run_id=run)

    assert answer.amount_usd == WORST_CASE
    assert await _books(world.factory) == _everywhere(WORST_CASE)
    [row] = await _reservations(world.factory)
    assert row.id == answer.reservation_id
    assert (row.status, row.reserved_usd) == ("reserved", WORST_CASE)
    assert (row.input_tokens, row.max_output_tokens) == (1_000, 1_000)
    assert (row.model_price_id, row.review_run_id) == (world.price, run)
    # Exactly: both are the now() of one transaction.
    assert row.expires_at == row.created_at + RESERVATION_TTL == answer.expires_at
    assert abs(row.created_at - before) < timedelta(minutes=1)
    periods = await _rows(world.factory, "SELECT * FROM budget_periods")
    kinds = {row.id: (row.scope, row.period) for row in periods}
    assert kinds[row.global_month_id] == ("global", "month")
    assert kinds[row.global_day_id] == ("global", "day")
    assert kinds[row.account_month_id] == ("account", "month")


async def test_a_run_of_another_repository_is_refused(world: World) -> None:
    # Also of the same account: the record would name the wrong repository.
    runs = [await _run(world.factory, r) for r in (world.sibling, world.stranger)]
    for run in (*runs, 999_999):
        answer = await _reserve(_gate(world), world.repository, review_run_id=run)
        assert answer is Refusal.WRONG_RUN

    assert await _books(world.factory) == {}
    assert await _reservations(world.factory) == []


async def test_a_new_owner_does_not_pay_for_a_run_of_the_former_one(
    world: World,
) -> None:
    run = await _run(world.factory, world.repository)
    await _execute(
        world.factory,
        "UPDATE repositories SET installation_id = :new WHERE id = :id",
        new=world.other_installation,
        id=world.repository,
    )

    answer = await _reserve(_gate(world), world.repository, review_run_id=run)

    assert answer is Refusal.WRONG_RUN
    assert await _books(world.factory) == {}


async def test_reservations_add_up_and_a_run_is_not_required(world: World) -> None:
    gate = _gate(world)
    await _reserved(gate, world.repository)
    # 2,000 in at 3 (the highest input price) and 500 out at 8 dollars.
    more = await _reserved(
        gate, world.repository, input_tokens=2_000, max_output_tokens=500
    )

    assert more.amount_usd == Decimal("0.01")
    assert await _books(world.factory) == _everywhere(WORST_CASE + Decimal("0.01"))
    assert [r.review_run_id for r in await _reservations(world.factory)] == [None] * 2


async def test_the_price_is_the_one_of_the_model_in_force(world: World) -> None:
    async with world.factory() as session, session.begin():
        await insert_price(session, model="test-model-2", output=Decimal(9))
        newer = await insert_price(session, output=Decimal(7))
        later = datetime.now(UTC) + timedelta(days=1)
        await insert_price(session, output=Decimal(1), effective_from=later)

    answer = await _reserved(_gate(world), world.repository)

    assert answer.amount_usd == Decimal("0.01")
    [row] = await _reservations(world.factory)
    assert row.model_price_id == newer


async def test_the_clock_of_the_application_does_not_matter(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Wrong(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "Wrong":
            return cls(2001, 1, 1, tzinfo=tz)

    for module in (queries, service):
        monkeypatch.setattr(module, "datetime", Wrong, raising=False)
        monkeypatch.setattr(module, "utc_now", lambda: Wrong.now(UTC), raising=False)

    gate = _gate(world)
    answer = await _reserved(gate, world.repository)
    assert await gate.dispatch(answer.reservation_id) is Dispatch.GO

    [row] = await _rows(
        world.factory,
        "SELECT r.expires_at = r.created_at + interval '10 minutes' AS expiry, "
        "now() - r.created_at < interval '1 minute' AS made, "
        "now() - r.dispatched_at < interval '1 minute' AS sent, "
        "d.starts_on = (r.created_at AT TIME ZONE 'UTC')::date AS today "
        "FROM budget_reservations r JOIN budget_periods d ON d.id = r.global_day_id",
    )
    assert tuple(row) == (True, True, True, True)


# --- The three limits ---------------------------------------------------------------


@pytest.mark.parametrize("scope", _SCOPES)
async def test_exactly_at_the_limit_is_allowed(world: World, scope: str) -> None:
    await _reserved(_gate(world, **{scope: WORST_CASE}), world.repository)

    assert await _books(world.factory) == _everywhere(WORST_CASE)


@pytest.mark.parametrize("scope", _SCOPES)
async def test_one_unit_too_little_is_refused_and_leaves_nothing(
    world: World, scope: str
) -> None:
    gate = _gate(world, **{scope: WORST_CASE - UNIT})

    with _counting_transactions() as begun:
        assert await _reserve(gate, world.repository) is _EXHAUSTED[scope]

    assert len(begun) == 1
    assert await _books(world.factory) == {}
    assert await _reservations(world.factory) == []


@pytest.mark.parametrize("scope", _SCOPES)
async def test_what_is_reserved_counts(world: World, scope: str) -> None:
    gate = _gate(world, **{scope: 2 * WORST_CASE - UNIT})
    await _reserved(gate, world.repository)

    assert await _reserve(gate, world.repository) is _EXHAUSTED[scope]

    assert await _books(world.factory) == _everywhere(WORST_CASE)
    assert await _statuses(world.factory) == ["reserved"]


@pytest.mark.parametrize("scope", _SCOPES)
async def test_what_is_spent_counts(world: World, scope: str) -> None:
    gate = _gate(world, **{scope: 2 * WORST_CASE - UNIT})
    first = await _reserved(gate, world.repository)
    assert await gate.dispatch(first.reservation_id) is Dispatch.GO
    [row] = await _reservations(world.factory)
    async with world.factory() as session, session.begin():
        await set_state(session, first.reservation_id, "settled_unknown")
        await book(
            session,
            PeriodIds(row.global_month_id, row.global_day_id, row.account_month_id),
        )

    assert await _reserve(gate, world.repository) is _EXHAUSTED[scope]

    assert await _books(world.factory) == _everywhere(NOTHING, WORST_CASE)


@pytest.mark.parametrize(
    ("held", "locked"),
    [
        ("global_month", []),
        ("global_day", ["global_month"]),
        ("account_month", ["global_month", "global_day"]),
    ],
)
async def test_the_budgets_are_locked_in_a_fixed_order(
    world: World, held: str, locked: list[str]
) -> None:
    async with world.factory() as session, session.begin():
        ids = await insert_periods(session)
    others = {name: id_ for name, id_ in ids._asdict().items() if name != held}
    gate = _gate(world)

    async with _holding(
        world.factory,
        "SELECT id FROM budget_periods WHERE id = :id FOR UPDATE",
        id=getattr(ids, held),
    ):
        task = asyncio.create_task(_reserve(gate, world.repository))
        await _until_waiting(world.factory)
        free = await _rows(
            world.factory, "SELECT id FROM budget_periods FOR UPDATE SKIP LOCKED"
        )
        free_ids = {row.id for row in free}
        assert [name for name, id_ in others.items() if id_ not in free_ids] == locked
    assert isinstance(await asyncio.wait_for(task, 10), Reserved)


# --- Who pays -----------------------------------------------------------------------


async def test_repositories_of_one_account_share_its_budget(world: World) -> None:
    gate = _gate(world, account_month=WORST_CASE)
    await _reserved(gate, world.repository)

    assert await _reserve(gate, world.sibling) is Refusal.ACCOUNT_MONTH
    # Another account is not affected, and pays for itself.
    await _reserved(gate, world.stranger)

    assert await _books(world.factory) == {
        "global_month": (2 * WORST_CASE, NOTHING),
        "global_day": (2 * WORST_CASE, NOTHING),
        f"account_month_{ACCOUNT}": (WORST_CASE, NOTHING),
        f"account_month_{OTHER_ACCOUNT}": (WORST_CASE, NOTHING),
    }


async def test_a_transferred_repository_charges_its_new_account(world: World) -> None:
    gate = _gate(world, account_month=WORST_CASE)
    await _reserved(gate, world.repository)
    await _execute(
        world.factory,
        "UPDATE repositories SET installation_id = :new WHERE id = :id",
        new=world.other_installation,
        id=world.repository,
    )

    await _reserved(gate, world.repository)

    books = await _books(world.factory)
    assert books[f"account_month_{ACCOUNT}"] == (WORST_CASE, NOTHING)
    assert books[f"account_month_{OTHER_ACCOUNT}"] == (WORST_CASE, NOTHING)


async def test_installing_the_app_again_opens_no_new_budget(world: World) -> None:
    gate = _gate(world, account_month=WORST_CASE)
    await _reserved(gate, world.repository)
    await _execute(
        world.factory,
        "UPDATE installations SET uninstalled_at = now() WHERE id = :id",
        id=world.installation,
    )
    again = await _installation(world.factory, 4243, ACCOUNT)
    await _execute(
        world.factory,
        "UPDATE repositories SET installation_id = :new WHERE id = :id",
        new=again,
        id=world.repository,
    )

    assert await _reserve(gate, world.repository) is Refusal.ACCOUNT_MONTH


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE installations SET suspended_at = now() WHERE id = :installation",
        "UPDATE installations SET uninstalled_at = now() WHERE id = :installation",
        "UPDATE repositories SET removed_at = now() WHERE id = :repository",
    ],
)
async def test_nobody_pays_for_a_repository_that_is_away(
    world: World, change: str
) -> None:
    ids = {"installation": world.installation, "repository": world.repository}
    used = {name: value for name, value in ids.items() if f":{name}" in change}
    await _execute(world.factory, change, **used)

    assert await _reserve(_gate(world), world.repository) is Refusal.NO_ACCOUNT

    assert await _books(world.factory) == {}
    # Everybody else goes on.
    await _reserved(_gate(world), world.stranger)


async def test_an_unknown_repository_has_no_account(world: World) -> None:
    # 701 is GitHub's id of a known one, not ours.
    assert await _reserve(_gate(world), 701) is Refusal.NO_ACCOUNT
    assert await _books(world.factory) == {}


# --- Price and tokens ---------------------------------------------------------------


async def test_without_a_price_in_force_nothing_is_reserved(world: World) -> None:
    later = datetime.now(UTC) + timedelta(hours=1)
    async with world.factory() as session, session.begin():
        await insert_price(session, model="test-model-2", effective_from=later)
    gate = _gate(world)

    for model in ("test-model-2", "test-model-3"):
        answer = await _reserve(gate, world.repository, model=model)
        assert answer is Refusal.NO_PRICE

    assert await _books(world.factory) == {}


async def test_the_price_covers_so_much_input_and_no_more(world: World) -> None:
    gate = _gate(world)

    answer = await _reserve(gate, world.repository, input_tokens=100_001)
    assert answer is Refusal.PRICE_DOES_NOT_COVER
    assert await _books(world.factory) == {}

    most = await _reserved(gate, world.repository, input_tokens=100_000)
    assert most.amount_usd == Decimal("0.308")


@pytest.mark.parametrize("name", ["input_tokens", "max_output_tokens"])
@pytest.mark.parametrize("count", [0, -1, True, 10.0])
async def test_an_impossible_number_of_tokens_is_a_mistake(
    world: World, name: str, count: Any
) -> None:
    with pytest.raises(InvalidAmountError):
        await _reserve(_gate(world), world.repository, **{name: count})

    assert await _books(world.factory) == {}


# --- Reserving at the same time -----------------------------------------------------


@pytest.mark.parametrize("scope", _SCOPES)
async def test_of_eight_at_once_only_those_that_fit_succeed(
    world: World, scope: str
) -> None:
    async with world.factory() as session, session.begin():
        today = (
            await session.execute(text("SELECT (now() AT TIME ZONE 'UTC')::date"))
        ).scalar_one()
        for name in _SCOPES:
            level, period = name.split("_")
            await insert_period(
                session,
                level,
                period,
                today.replace(day=1) if period == "month" else today,
                account=ACCOUNT if level == "account" else None,
                limit=3 * WORST_CASE if name == scope else PLENTY,
            )
    gate = _gate(world)

    async with _holding(world.factory, _HOLD_MONTH):
        tasks = [
            asyncio.create_task(
                _reserve(gate, world.sibling if n % 2 else world.repository)
            )
            for n in range(8)
        ]
        await _until_waiting(world.factory, 8)
    answers = await asyncio.wait_for(asyncio.gather(*tasks), 30)

    assert sum(isinstance(answer, Reserved) for answer in answers) == 3
    assert answers.count(_EXHAUSTED[scope]) == 5
    assert await _books(world.factory) == _everywhere(3 * WORST_CASE)
    assert await _statuses(world.factory) == ["reserved"] * 3


async def test_several_open_a_new_period_at_once(world: World) -> None:
    gate = _gate(world)
    async with world.factory() as first:
        # Somebody else is creating the month, so all of them wait. Then that
        # one gives up, and one of them has to do it.
        await insert_periods(first)
        repositories = [world.repository, world.sibling, world.stranger] * 2
        tasks = [asyncio.create_task(_reserve(gate, one)) for one in repositories]
        await _until_waiting(world.factory, 6)
        await first.rollback()
    answers = await asyncio.wait_for(asyncio.gather(*tasks), 30)

    assert all(isinstance(answer, Reserved) for answer in answers), answers
    assert await _books(world.factory) == {
        "global_month": (6 * WORST_CASE, NOTHING),
        "global_day": (6 * WORST_CASE, NOTHING),
        f"account_month_{ACCOUNT}": (4 * WORST_CASE, NOTHING),
        f"account_month_{OTHER_ACCOUNT}": (2 * WORST_CASE, NOTHING),
    }


# --- The emergency stop and other races ---------------------------------------------


async def test_during_a_stop_nothing_is_reserved(world: World) -> None:
    await _execute(world.factory, _PRESS_STOP)

    assert await _reserve(_gate(world), world.repository) is Refusal.EMERGENCY_STOP
    # Known before anything else is asked.
    assert await _reserve(_gate(world), 701) is Refusal.EMERGENCY_STOP
    assert await _books(world.factory) == {}


async def test_the_everyday_switch_is_not_decided_here(world: World) -> None:
    rows = await _rows(world.factory, "SELECT ai_enabled FROM app_settings")
    assert [row.ai_enabled for row in rows] == [False]

    await _reserved(_gate(world), world.repository)


async def _races(
    world: World, meanwhile: Callable[[], Awaitable[None]]
) -> Reserved | Refusal:
    """Reserve, and let something happen while it waits for the budget."""
    async with world.factory() as session, session.begin():
        await insert_periods(session)
    with _counting_transactions() as begun:
        async with _holding(world.factory, _HOLD_MONTH):
            task = asyncio.create_task(_reserve(_gate(world), world.repository))
            await _until_waiting(world.factory)
            await meanwhile()
            begun.clear()
        answer = await asyncio.wait_for(task, 10)
        # It did not start again by itself.
        assert begun == []
    assert await _books(world.factory) == _everywhere(NOTHING)
    assert await _reservations(world.factory) == []
    return answer


async def test_a_stop_pulled_while_a_reserve_waits_wins(world: World) -> None:
    async def stop() -> None:
        await _execute(world.factory, _PRESS_STOP)

    assert await _races(world, stop) is Refusal.EMERGENCY_STOP


async def test_a_stop_that_is_being_committed_is_waited_for(world: World) -> None:
    gate = _gate(world)
    async with _holding(world.factory, _PRESS_STOP):
        task = asyncio.create_task(_reserve(gate, world.repository))
        await _until_waiting(world.factory)

    assert await asyncio.wait_for(task, 10) is Refusal.EMERGENCY_STOP
    assert await _books(world.factory) == {}


async def test_a_price_that_came_in_between_means_try_again(world: World) -> None:
    async with world.factory() as pricing:
        # Its now() is before the one of the reserve, and it commits after
        # the reserve has read the old price.
        await insert_price(pricing, output=Decimal(9))

        async def publish() -> None:
            await pricing.commit()

        assert await _races(world, publish) is Refusal.TRY_AGAIN


async def test_the_periods_of_another_day_mean_try_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def tomorrow(session: AsyncSession, ctx: SystemContext) -> datetime:
        return await queries.database_now(session, ctx) + timedelta(days=1)

    monkeypatch.setattr(service, "database_now", tomorrow)

    assert await _reserve(_gate(world), world.repository) is Refusal.TRY_AGAIN
    assert await _books(world.factory) == {}


@pytest.mark.parametrize(
    ("message", "refusal"),
    [
        ("budget_reservations: the emergency stop is on", Refusal.EMERGENCY_STOP),
        ("budget_reservations: not the price in force", Refusal.TRY_AGAIN),
        ("budget_reservations: not the periods of today", Refusal.TRY_AGAIN),
    ],
)
async def test_a_race_can_be_lost_at_the_commit_too(
    world: World, message: str, refusal: Refusal
) -> None:
    with _refused_at_commit(message), _counting_transactions() as begun:
        assert await _reserve(_gate(world), world.repository) is refusal

    assert len(begun) == 1
    assert await _books(world.factory) == {}


@pytest.mark.parametrize(
    ("message", "code"),
    [
        # Nearly the same words.
        ("budget_reservations: the emergency stop is on fire", "23514"),
        ("the emergency stop is on", "23514"),
        # A mistake in the program, never a reason to ask again.
        ("budget_reservations: less than the worst case", "23514"),
        ("budget_periods: reserved above the limit", "23514"),
        # Not even a refusal.
        ("budget_reservations: the emergency stop is on", "57014"),
    ],
)
async def test_every_other_error_stays_an_error(
    world: World, message: str, code: str
) -> None:
    gate = _gate(world)
    waiting = await _reserved(gate, world.repository)

    with _refused_at_commit(message, code):
        with pytest.raises(DBAPIError):
            await _reserve(gate, world.repository)
        with pytest.raises(DBAPIError):
            await gate.dispatch(waiting.reservation_id)

    assert await _books(world.factory) == _everywhere(WORST_CASE)
    assert await _statuses(world.factory) == ["reserved"]


async def test_books_that_do_not_balance_are_an_error(world: World) -> None:
    def tamper(session: Session) -> None:
        session.execute(
            text("UPDATE budget_periods SET reserved_usd = reserved_usd + 0.001")
        )

    with (
        _on("before_commit", tamper),
        pytest.raises(IntegrityError, match="do not match the reservations"),
    ):
        await _reserve(_gate(world), world.repository)

    assert await _books(world.factory) == {}


# --- Dispatch -----------------------------------------------------------------------


async def test_go_is_given_once_and_is_on_record(world: World) -> None:
    gate = _gate(world)
    first = await _reserved(gate, world.repository)
    second = await _reserved(gate, world.repository)

    assert await gate.dispatch(first.reservation_id) is Dispatch.GO

    # Read through another connection: it was committed.
    sent, waiting = await _reservations(world.factory)
    assert (sent.status, waiting.status) == ("dispatched", "reserved")
    assert sent.dispatched_at >= sent.created_at
    assert waiting.dispatched_at is None
    # Sending frees nothing.
    assert await _books(world.factory) == _everywhere(2 * WORST_CASE)

    assert await gate.dispatch(first.reservation_id) is Dispatch.NOT_RESERVED
    assert (await _reservations(world.factory))[0] == sent
    assert await gate.dispatch(second.reservation_id) is Dispatch.GO


async def test_of_several_at_once_exactly_one_may_send(world: World) -> None:
    gate = _gate(world)
    reserved = await _reserved(gate, world.repository)

    async with _holding(world.factory, "SELECT id FROM budget_reservations FOR UPDATE"):
        tasks = [
            asyncio.create_task(gate.dispatch(reserved.reservation_id))
            for _ in range(4)
        ]
        await _until_waiting(world.factory, 4)
    answers = await asyncio.wait_for(asyncio.gather(*tasks), 10)

    assert sorted(answers) == [Dispatch.GO] + [Dispatch.NOT_RESERVED] * 3


async def test_an_unknown_reservation_is_not_sent(world: World) -> None:
    assert await _gate(world).dispatch(987_654) is Dispatch.NOT_RESERVED


@pytest.mark.parametrize(
    "way",
    [
        ("released",),
        ("dispatched", "settled"),
        ("dispatched", "settled_unknown"),
        ("dispatched", "not_charged"),
    ],
)
async def test_what_is_closed_is_not_sent(world: World, way: tuple[str, ...]) -> None:
    async with world.factory() as session, session.begin():
        periods = await insert_periods(session)
        closed = await insert_reservation(session, world.price, periods)
        for status in way:
            await set_state(session, closed, status)
        await book(session, periods)

    assert await _gate(world).dispatch(closed) is Dispatch.NOT_RESERVED
    assert await _statuses(world.factory) == [way[-1]]


async def test_what_has_expired_is_not_sent(world: World) -> None:
    async with world.factory() as session, session.begin():
        periods = await insert_periods(session)
        now = (await session.execute(text("SELECT now()"))).scalar_one()
        late = await insert_reservation(
            session,
            world.price,
            periods,
            created_at=now - RESERVATION_TTL,
            expires_at=now,
        )
        await book(session, periods)

    assert await _gate(world).dispatch(late) is Dispatch.EXPIRED
    assert await _statuses(world.factory) == ["reserved"]


async def test_during_a_stop_nothing_is_sent(world: World) -> None:
    gate = _gate(world)
    reserved = await _reserved(gate, world.repository)
    await _execute(world.factory, _PRESS_STOP)

    assert await gate.dispatch(reserved.reservation_id) is Dispatch.EMERGENCY_STOP
    assert await _statuses(world.factory) == ["reserved"]


async def test_a_stop_under_way_wins_against_a_dispatch(world: World) -> None:
    gate = _gate(world)
    reserved = await _reserved(gate, world.repository)

    async with _holding(world.factory, _PRESS_STOP):
        task = asyncio.create_task(gate.dispatch(reserved.reservation_id))
        await _until_waiting(world.factory)

    assert await asyncio.wait_for(task, 10) is Dispatch.EMERGENCY_STOP
    assert await _statuses(world.factory) == ["reserved"]


async def test_a_dispatch_refused_at_the_commit_is_no_go(world: World) -> None:
    gate = _gate(world)
    reserved = await _reserved(gate, world.repository)

    for message, answer in (
        ("budget_reservations: the emergency stop is on", Dispatch.EMERGENCY_STOP),
        (
            "budget_reservations: expired, cannot be sent any more",
            Dispatch.EXPIRED,
        ),
    ):
        with _refused_at_commit(message), _counting_transactions() as begun:
            assert await gate.dispatch(reserved.reservation_id) is answer
        assert len(begun) == 1
    assert await _statuses(world.factory) == ["reserved"]


async def test_a_connection_lost_before_the_commit_is_no_go(world: World) -> None:
    gate = _gate(world)
    reserved = await _reserved(gate, world.repository)

    def cut(session: Session) -> None:
        # The server ends this very connection.
        session.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))

    with (
        _on("before_commit", cut),
        _counting_transactions() as begun,
        pytest.raises(DBAPIError),
    ):
        await gate.dispatch(reserved.reservation_id)

    assert len(begun) == 1
    assert await _statuses(world.factory) == ["reserved"]


async def test_a_commit_nobody_heard_of_is_no_go_and_stays_sent(world: World) -> None:
    """The commit counted, but the answer got lost. Not sending is the safe
    side: the reservation is charged in full later."""
    gate = _gate(world)
    reserved = await _reserved(gate, world.repository)

    def lose_the_answer(session: Session) -> None:
        raise ConnectionError("the answer got lost")

    with (
        _on("after_commit", lose_the_answer),
        pytest.raises(ConnectionError, match="the answer got lost"),
    ):
        await gate.dispatch(reserved.reservation_id)

    assert await _statuses(world.factory) == ["dispatched"]
    assert await gate.dispatch(reserved.reservation_id) is Dispatch.NOT_RESERVED


# --- Logs and the system context ----------------------------------------------------


async def test_the_logs_have_ids_reasons_and_amounts_only(world: World) -> None:
    gate = _gate(world, account_month=WORST_CASE)
    run = await _run(world.factory, world.repository)
    with capture_logs() as lines:
        reserved = await _reserved(gate, world.repository, review_run_id=run)
        await _reserve(gate, world.repository)
        await gate.dispatch(reserved.reservation_id)
        await gate.dispatch(reserved.reservation_id)

    assert lines == [
        {
            "event": "budget_reserved",
            "log_level": "info",
            "reservation_id": reserved.reservation_id,
            "repository_id": world.repository,
            "review_run_id": run,
            "amount_usd": "0.01100000",
        },
        {
            "event": "budget_refused",
            "log_level": "warning",
            "reason": "account_month_exhausted",
            "repository_id": world.repository,
            "review_run_id": None,
        },
        {
            "event": "budget_dispatched",
            "log_level": "info",
            "reservation_id": reserved.reservation_id,
        },
        {
            "event": "budget_dispatch_refused",
            "log_level": "warning",
            "reservation_id": reserved.reservation_id,
            "reason": "not_reserved",
        },
    ]


class _Pretender(SystemContext):
    pass


@pytest.mark.parametrize("ctx", [None, "budget", _Pretender("budget")])
async def test_only_the_system_may_ask(ctx: Any) -> None:
    # No session: the question about the context comes first.
    session: Any = None
    periods: OpenPeriods = None  # type: ignore[assignment]
    for ask in (
        queries.database_now(session, ctx),
        queries.paying_account(session, ctx, 1),
        is_run_of(session, ctx, 1, 1),
        queries.set_aside(session, ctx, 1, WORST_CASE),
        queries.add_reservation(
            session,
            ctx,
            review_run_id=None,
            model_price_id=1,
            periods=periods,
            input_tokens=1,
            max_output_tokens=1,
            reserved_usd=WORST_CASE,
            expires_at=datetime.now(UTC),
        ),
        queries.mark_dispatched(session, ctx, 1),
    ):
        with pytest.raises(TypeError, match="a SystemContext is required"):
            await ask
