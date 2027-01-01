"""Accepting reviews within the quota of an account, on real PostgreSQL.

    installation 4242: repositories 701, 702     installation 5151: 703

Both belong to one account unless a test says otherwise: that is what an
account that uninstalled the App and installed it again looks like.
"""

import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ReviewRunStatus
from app.repositories import review_intake
from app.repositories.account_quotas import set_quota
from app.repositories.budget_reserve import database_now
from app.repositories.context import SystemContext
from app.repositories.reviews import ReceivedEvent
from app.services.review_quota import (
    Accepted,
    QuotaDefaults,
    QuotaExhausted,
    accept_run,
    quota_exhausted,
)
from support.accounts import SessionFactory
from support.authz import NO_SUCH_ID, TwoTenants, two_tenants
from support.installations import (
    ACCOUNT_ID,
    INSTALLATION_ID,
    OTHER_INSTALLATION_ID,
    at,
    envelope,
    installation_payload,
)

TEST = SystemContext("review_quota_tests")
OTHER_ACCOUNT = ACCOUNT_ID + 1
QUEUED = ReviewRunStatus.QUEUED
BLOCKED = ReviewRunStatus.QUOTA_BLOCKED
# The middle of a day in the middle of a month.
NOON = datetime(2026, 12, 15, 12, tzinfo=UTC)
EVENT = ReceivedEvent(NOON, authorized_consent_id=5, authorized_switch_on_number=1)


@pytest.fixture
async def t(session_factory: SessionFactory) -> TwoTenants:
    return await two_tenants(session_factory)


@pytest.fixture
async def live(committing_sessions: SessionFactory) -> TwoTenants:
    """The same world, in sessions that really commit."""
    return await two_tenants(committing_sessions)


async def _installation(t: TwoTenants, github_id: int = INSTALLATION_ID) -> int:
    async with t.world.factory() as session:
        found = await session.execute(
            text("SELECT id FROM installations WHERE github_installation_id = :id"),
            {"id": github_id},
        )
        return int(found.scalar_one())


async def _accept(
    t: TwoTenants,
    delivery_id: str,
    *,
    day: int = 10,
    month: int = 100,
    now: datetime | None = NOON,
    installation: int = INSTALLATION_ID,
    **changes: Any,
) -> Accepted:
    """``now`` None: the database's own, as the intake does it."""
    repository = t.repo_a if installation == INSTALLATION_ID else t.repo_c
    values = {
        "repository_id": repository,
        "installation_id": await _installation(t, installation),
        "pull_request_number": 7,
        "event": EVENT,
        "defaults": QuotaDefaults(day, month),
        **changes,
    }
    async with t.world.factory() as session, session.begin():
        return await accept_run(
            session,
            TEST,
            delivery_id=delivery_id,
            now=now or await database_now(session, TEST),
            **values,
        )


async def _statuses(t: TwoTenants, *names: str, **options: Any) -> list[str]:
    return [(await _accept(t, name, **options)).status.value for name in names]


async def _stored(t: TwoTenants) -> Counter[str]:
    async with t.world.factory() as session:
        found = await session.execute(text("SELECT status FROM review_runs"))
        return Counter(found.scalars())


async def _separate_accounts(t: TwoTenants) -> None:
    await t.world.execute(
        "UPDATE installations SET account_id = :account "
        "WHERE github_installation_id = :id",
        account=OTHER_ACCOUNT,
        id=OTHER_INSTALLATION_ID,
    )


# --- The numbers --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("day", "month"),
    [(-1, 5), (6, 5), (True, 5), (1, True), (1.0, 5), ("1", 5), (None, 5)],
)
def test_impossible_defaults_are_refused(day: Any, month: Any) -> None:
    with pytest.raises(ValueError, match="a quota is"):
        QuotaDefaults(day, month)


async def test_the_day_is_used_up_and_the_next_one_is_blocked(t: TwoTenants) -> None:
    assert await _statuses(t, "d-1", "d-2", "d-3", "d-4", day=2) == [
        "queued",
        "queued",
        "quota_blocked",
        "quota_blocked",
    ]
    # Blocked ones do not count: with one more, exactly one more gets in.
    assert await _statuses(t, "d-5", "d-6", day=3) == ["queued", "quota_blocked"]


async def test_the_month_is_used_up_across_its_days(t: TwoTenants) -> None:
    for number in range(3):
        accepted = await _accept(
            t, f"d-{number}", day=1, month=2, now=NOON + timedelta(days=number)
        )
        assert accepted.status is (QUEUED if number < 2 else BLOCKED)


async def test_a_quota_of_the_account_beats_the_defaults(t: TwoTenants) -> None:
    async def own(day: int, month: int) -> None:
        async with t.world.factory() as session, session.begin():
            await set_quota(
                session,
                TEST,
                ACCOUNT_ID,
                reviews_per_day=day,
                reviews_per_month=month,
            )

    await own(0, 0)
    assert await _statuses(t, "d-1") == ["quota_blocked"]
    await own(2, 2)
    assert await _statuses(t, "d-2", "d-3", "d-4", day=1) == [
        "queued",
        "queued",
        "quota_blocked",
    ]


@pytest.mark.parametrize("month", [0, 5])
async def test_zero_means_none_at_all(t: TwoTenants, month: int) -> None:
    assert await _statuses(t, "d-1", day=0, month=month) == ["quota_blocked"]


async def test_the_reason_says_what_has_to_pass(t: TwoTenants) -> None:
    await _accept(t, "d-1")

    async def why(day: int, month: int) -> QuotaExhausted | None:
        async with t.world.factory() as session, session.begin():
            return await quota_exhausted(
                session,
                TEST,
                ACCOUNT_ID,
                defaults=QuotaDefaults(day, month),
                now=NOON,
            )

    assert await why(2, 2) is None
    assert await why(1, 2) is QuotaExhausted.DAY
    # Both are used up: tomorrow would change nothing.
    assert await why(1, 1) is QuotaExhausted.MONTH
    assert await why(0, 1) is QuotaExhausted.NO_REVIEWS


@pytest.mark.parametrize("status", list(ReviewRunStatus))
async def test_a_review_counts_however_it_ended(
    t: TwoTenants, status: ReviewRunStatus
) -> None:
    first = await _accept(t, "d-1", day=1)
    # Written as it ended: a run cannot be moved to every state.
    await t.world.execute(
        "INSERT INTO review_runs (repository_id, installation_id, delivery_id, "
        "pull_request_number, status, event_received_at, created_at, "
        "authorized_consent_id, authorized_switch_on_number, end_reason) "
        "SELECT repository_id, installation_id, 'd-0', 8, :status, "
        "event_received_at, created_at, 1, 1, :reason FROM review_runs WHERE id = :id",
        status=status.value,
        reason="timed_out" if status.value in ("failed", "not_reviewed") else None,
        id=first.run_id,
    )
    await t.world.execute("DELETE FROM review_runs WHERE id = :id", id=first.run_id)
    free = {"skipped_no_consent", "skipped_reviews_off", "quota_blocked"}

    second = await _accept(t, "d-2", day=1)

    assert second.status is (QUEUED if status in free else BLOCKED)


# --- Days and months are UTC ----------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "second", "same_day", "same_month"),
    [
        ("2026-12-15T00:00:00", "2026-12-15T23:59:59.999999", True, True),
        ("2026-12-15T23:59:59.999999", "2026-12-16T00:00:00", False, True),
        ("2026-12-31T23:59:59.999999", "2027-01-01T00:00:00", False, False),
        ("2028-02-29T12:00:00", "2028-03-01T00:00:00", False, False),
        ("2026-12-01T00:00:00", "2026-12-31T23:59:59.999999", False, True),
    ],
)
async def test_a_day_and_a_month_end_at_midnight_utc(
    t: TwoTenants, first: str, second: str, same_day: bool, same_month: bool
) -> None:
    one, two = (datetime.fromisoformat(s).replace(tzinfo=UTC) for s in (first, second))
    await _accept(t, "d-1", now=one)

    async with t.world.factory() as session, session.begin():
        # Whatever time zone the connection has.
        await session.execute(text("SET LOCAL TIME ZONE 'Asia/Kolkata'"))
        counted = await review_intake.count_reviews(session, TEST, ACCOUNT_ID, now=two)
        # And whatever offset the moment is written with.
        again = await review_intake.count_reviews(
            session,
            TEST,
            ACCOUNT_ID,
            now=two.astimezone(timezone(timedelta(hours=-11))),
        )

    assert (counted.today, counted.this_month) == (int(same_day), int(same_month))
    assert again == counted


async def test_a_time_without_an_offset_is_refused(t: TwoTenants) -> None:
    with pytest.raises(ValueError, match="offset"):
        await _accept(t, "d-1", now=datetime(2026, 12, 15))


# --- Whose reviews ------------------------------------------------------------------


async def test_one_account_never_uses_up_the_reviews_of_another(
    t: TwoTenants,
) -> None:
    await _separate_accounts(t)

    assert await _statuses(t, "a-1", "a-2", day=1) == ["queued", "quota_blocked"]
    assert await _statuses(
        t, "b-1", "b-2", day=1, installation=OTHER_INSTALLATION_ID
    ) == ["queued", "quota_blocked"]


async def test_all_repositories_of_an_account_share_its_reviews(t: TwoTenants) -> None:
    await _accept(t, "d-1", day=1)

    second = await _accept(t, "d-2", day=1, repository_id=t.repo_b)

    assert second.status is BLOCKED


async def test_installing_the_app_again_does_not_start_at_zero(t: TwoTenants) -> None:
    await _accept(t, "d-1", day=1)
    await t.world.events().on_installation(
        envelope("installation", "deleted", at(5)),
        installation_payload("deleted", at(5)),
    )

    # The new installation has another id, and the same account.
    second = await _accept(t, "d-2", day=1, installation=OTHER_INSTALLATION_ID)

    assert second.status is BLOCKED


async def test_after_a_transfer_the_former_owner_still_has_used_them(
    t: TwoTenants,
) -> None:
    await _separate_accounts(t)
    await _accept(t, "d-1", day=1)
    await t.world.execute(
        "UPDATE repositories SET installation_id = :new WHERE id = :id",
        new=await _installation(t, OTHER_INSTALLATION_ID),
        id=t.repo_a,
    )

    # 702 stayed with the former owner.
    assert (await _accept(t, "d-2", day=1, repository_id=t.repo_b)).status is BLOCKED
    # The new owner has not used any: what the module says cannot be avoided.
    moved = await _accept(
        t, "d-3", day=1, installation=OTHER_INSTALLATION_ID, repository_id=t.repo_a
    )
    assert moved.status is QUEUED


# --- One delivery, one run ------------------------------------------------------------


@pytest.mark.parametrize("day", [0, 2])
async def test_a_delivery_that_comes_twice_is_one_run_and_counts_once(
    t: TwoTenants, day: int
) -> None:
    first = await _accept(t, "d-1", day=day)
    # Also if there is more, or less, room by now.
    again = await _accept(t, "d-1", day=2 - day)

    assert first.created and not again.created
    assert (again.run_id, again.status) == (first.run_id, first.status)
    assert (await _stored(t)).total() == 1
    if day:
        assert await _statuses(t, "d-2", "d-3", day=2) == ["queued", "quota_blocked"]


async def test_the_run_keeps_the_snapshot_of_its_event(t: TwoTenants) -> None:
    made = await _accept(t, "d-1", pull_request_number=12)

    async with t.world.factory() as session:
        row = (await session.execute(text("SELECT * FROM review_runs"))).one()
    assert (row.id, row.repository_id, row.pull_request_number, row.status) == (
        made.run_id,
        t.repo_a,
        12,
        "queued",
    )
    assert (row.authorized_consent_id, row.authorized_switch_on_number) == (5, 1)
    assert (row.event_received_at, row.created_at) == (NOON, NOON)
    assert row.notice_claimed_at is None


@pytest.mark.parametrize("missing", [(None, 1), (5, None)])
async def test_an_event_that_was_not_authorized_is_not_accepted(
    t: TwoTenants, missing: tuple[int | None, int | None]
) -> None:
    with pytest.raises(ValueError, match="not authorized"):
        await _accept(t, "d-1", event=ReceivedEvent(NOON, *missing))
    assert not await _stored(t)


async def test_an_unknown_installation_or_repository_is_an_error(
    t: TwoTenants,
) -> None:
    with pytest.raises(NoResultFound):
        await _accept(t, "d-1", installation_id=NO_SUCH_ID)
    with pytest.raises(IntegrityError):
        await _accept(t, "d-1", repository_id=NO_SUCH_ID)


async def test_nothing_is_committed_for_the_caller(t: TwoTenants) -> None:
    installation = await _installation(t)
    async with t.world.factory() as session:
        await accept_run(
            session,
            TEST,
            repository_id=t.repo_a,
            installation_id=installation,
            delivery_id="d-1",
            pull_request_number=7,
            event=EVENT,
            defaults=QuotaDefaults(1, 1),
            now=NOON,
        )
        await session.rollback()

    assert not await _stored(t)


# --- At the same time -----------------------------------------------------------------


async def _until_waiting(factory: SessionFactory, count: int) -> None:
    """Returns when ``count`` transactions wait for a lock."""
    for _ in range(400):
        async with factory() as session:
            found = await session.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = "
                    "current_database() AND cardinality(pg_blocking_pids(pid)) > 0"
                )
            )
            if found.scalar_one() >= count:
                return
        await asyncio.sleep(0.02)
    raise AssertionError("nobody waited")


async def test_of_fifty_at_once_exactly_ten_get_in(live: TwoTenants) -> None:
    # Over two installations of the same account.
    places = (INSTALLATION_ID, OTHER_INSTALLATION_ID)
    await asyncio.gather(
        *(
            _accept(live, f"d-{n}", day=10, now=None, installation=places[n % 2])
            for n in range(50)
        )
    )

    stored = await _stored(live)
    assert stored.pop("quota_blocked") == 40
    # All for one pull request, so the later ones took over.
    assert set(stored) == {"queued", "superseded"}
    assert sum(stored.values()) == 10


async def _holding(live: TwoTenants, session: AsyncSession, delivery: str) -> Accepted:
    """An accepted review whose transaction is still open."""
    return await accept_run(
        session,
        TEST,
        repository_id=live.repo_a,
        installation_id=await _installation(live),
        delivery_id=delivery,
        pull_request_number=7,
        event=EVENT,
        defaults=QuotaDefaults(1, 1),
        now=NOON,
    )


@pytest.mark.parametrize("committed", [True, False])
async def test_the_second_one_waits_and_sees_what_became_of_the_first(
    live: TwoTenants, committed: bool
) -> None:
    async with live.world.factory() as first:
        await _holding(live, first, "d-1")
        task = asyncio.create_task(_accept(live, "d-2", day=1, month=1))
        await _until_waiting(live.world.factory, 1)
        if committed:
            await first.commit()
        else:
            await first.rollback()

    second = await asyncio.wait_for(task, 20)
    assert second.status is (BLOCKED if committed else QUEUED)


async def test_the_same_delivery_twice_at_once_is_one_run(live: TwoTenants) -> None:
    async with live.world.factory() as first:
        made = await _holding(live, first, "d-1")
        task = asyncio.create_task(_accept(live, "d-1", day=1))
        await _until_waiting(live.world.factory, 1)
        await first.commit()

    assert await asyncio.wait_for(task, 20) == Accepted(made.run_id, QUEUED, False)


async def test_another_account_does_not_wait(live: TwoTenants) -> None:
    await _separate_accounts(live)
    async with live.world.factory() as first:
        await _holding(live, first, "d-1")
        other = await asyncio.wait_for(
            _accept(live, "d-2", day=1, installation=OTHER_INSTALLATION_ID), 10
        )
        await first.rollback()

    assert other.status is QUEUED


# --- The queries ----------------------------------------------------------------------


async def test_every_query_needs_a_system_context(t: TwoTenants) -> None:
    target = review_intake.NoticeTarget(1, 1, 1, 1, 1, 1)
    fake: Any = object()
    async with t.world.factory() as session:
        calls = [
            review_intake.account_of(session, fake, 1),
            review_intake.take_account_turn(session, fake, 1),
            review_intake.run_of_delivery(session, fake, "d"),
            review_intake.count_reviews(session, fake, 1, now=NOON),
            review_intake.add_run(
                session,
                fake,
                repository_id=1,
                installation_id=1,
                delivery_id="d",
                pull_request_number=1,
                status=QUEUED,
                event=EVENT,
                now=NOON,
            ),
            review_intake.notice_target(session, fake, 1, current_version="v1"),
            review_intake.take_notice_turn(session, fake, target),
            review_intake.claim_notice(session, fake, target, now=NOON),
        ]
        for call in calls:
            with pytest.raises(TypeError, match="SystemContext"):
                await call
