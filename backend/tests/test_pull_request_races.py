"""Pull request events together with crashes, retries, duplicates, people
and installation events.

Everything here REALLY commits, each transaction on its own connection
(``committing_sessions``), and goes through the real processor, the real
handlers and the real services. Only GitHub is a stand-in.

"While" is never a matter of luck or of sleeping: a transaction is stopped
at a known place and held open, the other side runs, and where somebody has
to wait, PostgreSQL itself is asked who waits for whom. The time limits are
only there to turn a hang into a failure.

The world of ``support.authz.two_tenants``:

    installation 4242: repositories 701, 702     installation 5151: 703
    ALICE: 701 admin, 702 read                   BOB: 703 write
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest
import respx
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.permissions import Permission
from app.core.errors import ConflictError, NotFoundError
from app.github.webhook_events import WebhookEnvelope
from app.models import ReviewRun
from app.repositories import consents, review_runs
from app.services.consents import RequestRecord
from app.services.installations import InstallationSyncService
from app.services.pull_requests import PullRequestIntake
from app.services.review_quota import QuotaDefaults
from app.services.sessions import SignedInUser
from app.services.webhook_deliveries import (
    MAX_ATTEMPTS,
    RETRY_WAITS,
    IntakeOutcome,
)
from app.services.webhook_processing import (
    ProcessOutcome,
    WebhookProcessor,
    build_handlers,
)
from support.accounts import SessionFactory
from support.authz import TwoTenants, two_tenants
from support.consent import proof_for
from support.deliveries import LEAK_MARKER, delivery, record
from support.installations import (
    INSTALLATION_ID,
    OTHER_INSTALLATION_ID,
    REPO_A,
    REPO_B,
    REPO_C,
    RecordingTokenCache,
    at,
    envelope,
    installation_payload,
    installation_row,
    repositories_payload,
)

ID, SECOND = "delivery-0001", "delivery-0002"
NUMBER = 17
LIMIT = 20.0
REQUEST = RequestRecord(
    method="DELETE", route="/api/v1/repos/{repo_id}/consent", request_id="request-0001"
)

Hook = Callable[[AsyncSession], Awaitable[None]]
Happening = Callable[[TwoTenants], Awaitable[None]]


@pytest.fixture(autouse=True)
def _nobody_is_called(http_mock: respx.MockRouter) -> Iterator[None]:
    """For every test of this file: not one HTTP request."""
    yield
    assert len(http_mock.calls) == 0


@pytest.fixture
async def t(committing_sessions: SessionFactory) -> TwoTenants:
    return await two_tenants(committing_sessions)


# --- The worker --------------------------------------------------------------------


class Worker:
    """The real processor with the real handlers.

    A test may step in at two places of the pull request handler, inside
    its transaction: before it asks the gate, and after it wrote its run.
    """

    def __init__(self, t: TwoTenants, *, reviews: int = 10) -> None:
        handlers = build_handlers(
            InstallationSyncService(RecordingTokenCache(), clock=t.world.clock),
            PullRequestIntake(text_version="v1", quota=QuotaDefaults(reviews, reviews)),
        )
        self._intake = handlers["pull_request"]
        self.before: Hook | None = None
        self.after: Hook | None = None
        # What the handler answered, and how many runs its own transaction
        # saw at that moment. One entry per call.
        self.answers: list[str] = []
        self.written: list[int] = []
        self._processor = WebhookProcessor(
            t.world.factory,
            {**handlers, "pull_request": self._handle},
            clock=t.world.clock,
        )

    async def _handle(
        self, session: AsyncSession, envelope: WebhookEnvelope, payload: dict[str, Any]
    ) -> str:
        if self.before is not None:
            await self.before(session)
        answer = await self._intake(session, envelope, payload)
        self.answers.append(str(answer))
        runs = await session.execute(select(func.count()).select_from(ReviewRun))
        self.written.append(int(runs.scalar_one()))
        if self.after is not None:
            await self.after(session)
        return answer

    async def process(self, delivery_id: str = ID) -> ProcessOutcome:
        return await asyncio.wait_for(self._processor.process(delivery_id), LIMIT)


class Pause:
    """A hook that stops the handler and keeps its transaction open."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.go_on = asyncio.Event()
        self.pid = 0
        self.outcome: ProcessOutcome | None = None

    async def __call__(self, session: AsyncSession) -> None:
        self.pid = await _pid(session)
        self.reached.set()
        await self.go_on.wait()


@asynccontextmanager
async def _held_open(
    t: TwoTenants,
    delivery_id: str = ID,
    *,
    before_the_gate: bool = False,
    reviews: int = 10,
) -> AsyncIterator[Pause]:
    """While the block runs, a worker is in the middle of this delivery:
    everything is written and nothing committed (or, ``before_the_gate``,
    the transaction is open and the gate not yet asked). It finishes when
    the block is left."""
    worker, pause = Worker(t, reviews=reviews), Pause()
    if before_the_gate:
        worker.before = pause
    else:
        worker.after = pause
    task = asyncio.create_task(worker.process(delivery_id))
    try:
        await asyncio.wait_for(pause.reached.wait(), LIMIT)
        yield pause
        assert not task.done()
    finally:
        pause.go_on.set()
        pause.outcome = await task


async def _pid(session: AsyncSession) -> int:
    """PostgreSQL's number for the connection of this session."""
    return int((await session.execute(text("SELECT pg_backend_pid()"))).scalar_one())


async def _until_blocked_by(t: TwoTenants, pid: int) -> None:
    """Returns when a transaction waits for a lock ``pid`` holds."""
    for _ in range(400):
        async with t.world.factory() as session:
            found = await session.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE :pid = ANY(pg_blocking_pids(pid))"
                ),
                {"pid": pid},
            )
            if found.scalar_one():
                return
        await asyncio.sleep(0.02)
    raise AssertionError("nobody waited")


async def _is_held(t: TwoTenants, table: str, row_id: int) -> bool:
    """Whether somebody holds any lock on this row."""
    try:
        async with t.world.factory() as session, session.begin():
            await session.execute(
                text(f"SELECT id FROM {table} WHERE id = :id FOR UPDATE NOWAIT"),  # noqa: S608
                {"id": row_id},
            )
    except DBAPIError:
        return True
    return False


# --- What happens ------------------------------------------------------------------


def _body(installation_id: int = INSTALLATION_ID, number: int = NUMBER) -> bytes:
    return json.dumps(
        {
            "action": "opened",
            "number": number,
            "installation": {"id": installation_id},
            "repository": {"id": REPO_A, "full_name": LEAK_MARKER},
        }
    ).encode()


async def _receive(
    t: TwoTenants, delivery_id: str = ID, *, installation_id: int = INSTALLATION_ID
) -> tuple[datetime, IntakeOutcome]:
    """The API records an event about 701 now. A second passes."""
    now = t.world.clock()
    outcome = await record(
        t.world.factory,
        delivery_id,
        _body(installation_id),
        installation_id=installation_id,
        repository_id=REPO_A,
        received_at=now,
    )
    t.world.clock.advance(seconds=1)
    return now, outcome


async def _give(t: TwoTenants) -> None:
    await t.world.consent().give(t.alice, t.repo_a, accepted_version="v1")
    t.world.clock.advance(seconds=1)


async def _enable(t: TwoTenants) -> None:
    await t.world.consent().enable_reviews(t.alice, t.repo_a)


async def _on(t: TwoTenants) -> None:
    await _give(t)
    await _enable(t)


async def _withdraw(t: TwoTenants) -> None:
    state = await t.world.consent().withdraw(t.alice, t.repo_a, request=REQUEST)
    assert state.active is False
    t.world.clock.advance(seconds=1)


async def _withdraw_and_consent_again(t: TwoTenants) -> None:
    await _withdraw(t)
    await _on(t)


async def _disable(t: TwoTenants) -> None:
    state = await t.world.consent().disable_reviews(t.alice, t.repo_a)
    assert state.reviews_enabled is False


async def _resync(t: TwoTenants) -> None:
    await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: "read"})
    t.world.clock.advance(seconds=1)


# Everything an installation event can do to a repository.
KINDS = ["suspend", "deleted", "removed", "transferred"]


async def _event_in(session: AsyncSession, t: TwoTenants, kind: str) -> None:
    """The handler of an installation event, inside the given transaction.
    ``transferred``: 701 is added to installation 5151."""
    service = InstallationSyncService(RecordingTokenCache(), clock=t.world.clock)
    if kind in ("suspend", "deleted"):
        result = await service.on_installation(
            session,
            envelope("installation", kind, at(5)),
            installation_payload(
                kind, at(5), suspended_at=at(5) if kind == "suspend" else None
            ),
        )
    else:
        owner = OTHER_INSTALLATION_ID if kind == "transferred" else INSTALLATION_ID
        action = "added" if kind == "transferred" else "removed"
        result = await service.on_installation_repositories(
            session,
            envelope("installation_repositories", action, at(5), installation_id=owner),
            repositories_payload(action, at(5), REPO_A, installation_id=owner),
        )
    assert result == "applied"
    # Everything the event writes is sent, not only prepared.
    await session.flush()


async def _event(t: TwoTenants, kind: str) -> None:
    async with t.world.factory() as session, session.begin():
        await _event_in(session, t, kind)


async def _bob_takes_over(t: TwoTenants) -> None:
    """701 is transferred to Bob's installation, and both are synced."""
    await _event(t, "transferred")
    t.world.clock.advance(seconds=1)
    await t.world.sync(t.alice, i4242={REPO_B: "read"})
    await t.world.sync(t.bob, i5151={REPO_A: "admin", REPO_C: "write"})
    t.world.clock.advance(seconds=1)


# --- What is left --------------------------------------------------------------------


async def _runs(t: TwoTenants) -> list[ReviewRun]:
    async with t.world.factory() as session:
        found = await session.execute(select(ReviewRun).order_by(ReviewRun.id))
        return list(found.scalars())


async def _installation_pk(t: TwoTenants, github_id: int = INSTALLATION_ID) -> int:
    row = await installation_row(t.world.factory, github_id)
    assert row is not None
    return row.id


async def _shown_to(t: TwoTenants, user: SignedInUser) -> list[str]:
    """The delivery ids of the runs of 701 this user is shown."""
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, user, t.repo_a, Permission.READ
        )
        found = await review_runs.list_runs(session, grant, limit=50)
        return [run.delivery_id for run in found]


async def _nothing_happened(t: TwoTenants, *, attempts: int = 1) -> None:
    """No run, no "processed" mark, and the payload is there for the next
    attempt."""
    assert await _runs(t) == []
    row = await delivery(t.world.factory, ID)
    assert (row.status, row.result, row.attempts) == ("queued", None, attempts)
    assert bytes(row.payload) == _body()
    assert row.finished_at is None


async def _ended_as(
    t: TwoTenants, result: str, *, attempts: int = 1, delivery_id: str = ID
) -> None:
    row = await delivery(t.world.factory, delivery_id)
    assert (row.status, row.result, row.attempts) == ("processed", result, attempts)
    assert row.payload is None


async def _one_run(t: TwoTenants, status: str, received_at: datetime) -> ReviewRun:
    (run,) = await _runs(t)
    assert (run.delivery_id, run.pull_request_number) == (ID, NUMBER)
    assert run.status == status
    assert run.event_received_at == received_at
    assert run.repository_id == t.repo_a
    assert run.installation_id == await _installation_pk(t)
    return run


# --- All or nothing ------------------------------------------------------------------


async def _the_handler_fails(session: AsyncSession) -> None:
    raise ConnectionError(LEAK_MARKER)


async def _the_database_refuses_the_commit(session: AsyncSession) -> None:
    """Every statement succeeds; PostgreSQL answers COMMIT with an error.
    A constraint that is checked at the commit only is broken on purpose,
    in a temporary table that is gone with the transaction."""
    await session.execute(
        text(
            "CREATE TEMPORARY TABLE refuses_the_commit "
            "(n integer UNIQUE DEFERRABLE INITIALLY DEFERRED) ON COMMIT DROP"
        )
    )
    await session.execute(text("INSERT INTO refuses_the_commit VALUES (1), (1)"))


@pytest.mark.parametrize(
    ("failure", "error_type"),
    [
        (_the_handler_fails, "ConnectionError"),
        (_the_database_refuses_the_commit, "IntegrityError"),
    ],
    ids=["after the insert", "at the commit"],
)
async def test_a_failure_after_the_run_was_written_leaves_no_run_and_the_retry_one(
    t: TwoTenants, failure: Hook, error_type: str
) -> None:
    received_at, _ = await _receive(t)
    worker = Worker(t)
    worker.after = failure

    assert await worker.process() is ProcessOutcome.FAILED

    # The run had been written: it was taken back, not forgotten.
    assert worker.written == [1]
    await _nothing_happened(t)
    row = await delivery(t.world.factory, ID)
    # The class of the error, never its message.
    assert row.error_type == error_type

    worker.after = None
    t.world.clock.advance(seconds=RETRY_WAITS[0].total_seconds())
    assert await worker.process() is ProcessOutcome.PROCESSED
    await _ended_as(t, "skipped_no_consent", attempts=2)
    await _one_run(t, "skipped_no_consent", received_at)


async def test_a_worker_whose_connection_dies_leaves_no_run_and_the_retry_one(
    t: TwoTenants,
) -> None:
    received_at, _ = await _receive(t)

    async with _held_open(t) as pause:
        # What the database sees when the worker's process is killed.
        async with t.world.factory() as session, session.begin():
            await session.execute(
                text("SELECT pg_terminate_backend(:pid, 10000)"), {"pid": pause.pid}
            )
        await _nothing_happened(t)

    assert pause.outcome is ProcessOutcome.FAILED
    await _nothing_happened(t)

    t.world.clock.advance(seconds=RETRY_WAITS[0].total_seconds())
    assert await Worker(t).process() is ProcessOutcome.PROCESSED
    await _one_run(t, "skipped_no_consent", received_at)


async def test_a_worker_that_is_shut_down_leaves_no_run_and_the_retry_one(
    t: TwoTenants,
) -> None:
    received_at, _ = await _receive(t)
    worker, pause = Worker(t), Pause()
    worker.after = pause
    job = asyncio.create_task(worker.process())
    await asyncio.wait_for(pause.reached.wait(), LIMIT)

    # What arq does to a running job when the worker stops.
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job

    assert worker.written == [1]
    await _nothing_happened(t)
    # Nothing is noted: it is due again by itself.
    assert (await delivery(t.world.factory, ID)).error_type is None

    t.world.clock.advance(seconds=RETRY_WAITS[0].total_seconds())
    assert await Worker(t).process() is ProcessOutcome.PROCESSED
    await _ended_as(t, "skipped_no_consent", attempts=2)
    await _one_run(t, "skipped_no_consent", received_at)


async def test_a_commit_whose_answer_got_lost_is_not_repeated(t: TwoTenants) -> None:
    """The database committed, and the worker never heard of it."""
    received_at, _ = await _receive(t)

    async def the_answer_gets_lost(session: AsyncSession) -> None:
        def lost(_: Any) -> None:
            raise ConnectionError

        event.listen(session.sync_session, "after_commit", lost, once=True)

    worker = Worker(t)
    worker.after = the_answer_gets_lost

    # The worker takes it for a failure and will be asked again ...
    assert await worker.process() is ProcessOutcome.FAILED
    # ... but the delivery is done, and its failure note is dropped.
    await _ended_as(t, "skipped_no_consent")
    worker.after = None
    t.world.clock.advance(hours=2)
    assert await worker.process() is ProcessOutcome.SKIPPED
    assert len(worker.answers) == 1
    await _one_run(t, "skipped_no_consent", received_at)


async def _give_up(t: TwoTenants) -> None:
    """Five attempts, each of which wrote its run and then failed."""
    worker = Worker(t)
    worker.after = _the_handler_fails
    for attempt in range(1, MAX_ATTEMPTS + 1):
        last = attempt == MAX_ATTEMPTS
        expected = ProcessOutcome.DEAD if last else ProcessOutcome.FAILED
        assert await worker.process() is expected
        assert await _runs(t) == []
        if not last:
            waiting = await delivery(t.world.factory, ID)
            t.world.clock.now = waiting.next_attempt_at
    row = await delivery(t.world.factory, ID)
    assert (row.status, row.result) == ("dead", "attempts_exhausted")
    assert row.payload is None
    t.world.clock.advance(seconds=1)


async def test_an_event_that_was_given_up_leaves_no_run(t: TwoTenants) -> None:
    await _receive(t)

    await _give_up(t)

    t.world.clock.advance(days=1)
    assert await Worker(t).process() is ProcessOutcome.SKIPPED
    assert await _runs(t) == []


async def test_a_given_up_event_that_is_redelivered_is_judged_by_its_first_arrival(
    t: TwoTenants,
) -> None:
    first_arrival, _ = await _receive(t)
    await _give_up(t)
    # Consent is given and the reviews are switched on in between.
    await _resync(t)
    await _on(t)

    redelivered_at, outcome = await _receive(t)
    assert outcome is IntakeOutcome.REQUEUED
    assert redelivered_at > first_arrival
    assert await Worker(t).process() is ProcessOutcome.PROCESSED

    # GitHub sent it again after the consent. It is still the old event.
    await _ended_as(t, "skipped_no_consent")
    await _one_run(t, "skipped_no_consent", first_arrival)


async def test_a_redelivered_event_keeps_the_consent_it_arrived_under(
    t: TwoTenants,
) -> None:
    await _on(t)
    first_arrival, _ = await _receive(t)
    await _give_up(t)

    _, outcome = await _receive(t)
    assert outcome is IntakeOutcome.REQUEUED
    # The five failed attempts used nothing up.
    await Worker(t, reviews=1).process()

    await _ended_as(t, "queued")
    await _one_run(t, "queued", first_arrival)


# --- Duplicates ----------------------------------------------------------------------


async def test_two_workers_with_the_same_event_write_one_run(t: TwoTenants) -> None:
    received_at, _ = await _receive(t)

    async with _held_open(t):
        # The other worker finds the delivery taken, also when its clock
        # says that a retry is due.
        other = Worker(t)
        assert await other.process() is ProcessOutcome.SKIPPED
        t.world.clock.advance(hours=2)
        assert await other.process() is ProcessOutcome.SKIPPED
        t.world.clock.advance(hours=-2)
        assert other.answers == []

    await _ended_as(t, "skipped_no_consent", attempts=1)
    await _one_run(t, "skipped_no_consent", received_at)


async def test_many_workers_at_the_same_moment_write_one_run(t: TwoTenants) -> None:
    received_at, _ = await _receive(t)
    workers = [Worker(t) for _ in range(8)]

    outcomes = await asyncio.gather(*(worker.process() for worker in workers))

    assert sorted(outcomes) == [ProcessOutcome.PROCESSED] + [ProcessOutcome.SKIPPED] * 7
    assert sum(len(worker.answers) for worker in workers) == 1
    await _ended_as(t, "skipped_no_consent", attempts=1)
    await _one_run(t, "skipped_no_consent", received_at)


async def test_an_event_that_is_delivered_again_after_its_end_changes_nothing(
    t: TwoTenants,
) -> None:
    received_at, _ = await _receive(t)
    await Worker(t).process()
    # By now everything is on. The old event stays what it was.
    await _on(t)

    _, outcome = await _receive(t)

    assert outcome is IntakeOutcome.DUPLICATE
    assert await Worker(t).process() is ProcessOutcome.SKIPPED
    await _ended_as(t, "skipped_no_consent")
    await _one_run(t, "skipped_no_consent", received_at)


async def test_two_events_of_one_pull_request_at_the_same_moment_are_two_runs(
    t: TwoTenants,
) -> None:
    await _receive(t)
    await _receive(t, SECOND)

    async with _held_open(t):
        # The second does not wait for the first.
        assert await Worker(t).process(SECOND) is ProcessOutcome.PROCESSED
        assert [run.delivery_id for run in await _runs(t)] == [SECOND]

    runs = await _runs(t)
    assert {run.delivery_id for run in runs} == {ID, SECOND}
    assert {run.pull_request_number for run in runs} == {NUMBER}


async def test_two_events_at_once_share_the_last_review_of_the_account(
    t: TwoTenants,
) -> None:
    await _on(t)
    await _receive(t)
    await _receive(t, SECOND)

    async with _held_open(t, reviews=1) as pause:
        # Accepted and not committed yet. The second has to wait for it:
        # otherwise it would count without it.
        second = asyncio.create_task(Worker(t, reviews=1).process(SECOND))
        await _until_blocked_by(t, pause.pid)
        assert not second.done()

    assert await asyncio.wait_for(second, LIMIT) is ProcessOutcome.PROCESSED
    await _ended_as(t, "queued")
    await _ended_as(t, "quota_blocked", delivery_id=SECOND)
    assert {run.delivery_id: run.status for run in await _runs(t)} == {
        ID: "queued",
        SECOND: "quota_blocked",
    }


# --- Consent at both moments ----------------------------------------------------------


async def test_a_consent_from_before_the_event_that_still_stands_lets_it_through(
    t: TwoTenants,
) -> None:
    await _on(t)
    received_at, _ = await _receive(t)
    # However long it waits.
    t.world.clock.advance(hours=3)

    assert await Worker(t).process() is ProcessOutcome.PROCESSED

    await _ended_as(t, "queued")
    await _one_run(t, "queued", received_at)


@pytest.mark.parametrize(
    ("before", "meanwhile"),
    [(_on, _withdraw), (_on, _withdraw_and_consent_again), (None, _on)],
    ids=["withdrawn", "withdrawn and given again", "given only then"],
)
async def test_what_happens_to_the_consent_while_an_event_waits_stops_the_event(
    t: TwoTenants, before: Happening | None, meanwhile: Happening
) -> None:
    if before is not None:
        await before(t)
    received_at, _ = await _receive(t)
    await meanwhile(t)

    assert await Worker(t).process() is ProcessOutcome.PROCESSED

    await _ended_as(t, "skipped_no_consent")
    await _one_run(t, "skipped_no_consent", received_at)


@pytest.mark.parametrize(
    "meanwhile",
    [_withdraw, _withdraw_and_consent_again],
    ids=["withdrawn", "withdrawn and given again"],
)
async def test_the_answer_of_a_failed_attempt_is_worth_nothing_for_the_next(
    t: TwoTenants, meanwhile: Happening
) -> None:
    await _on(t)
    received_at, _ = await _receive(t)
    worker = Worker(t)
    worker.after = _the_handler_fails
    assert await worker.process() is ProcessOutcome.FAILED
    assert (worker.answers, worker.written) == (["queued"], [1])
    await _nothing_happened(t)

    await meanwhile(t)
    worker.after = None
    t.world.clock.advance(seconds=RETRY_WAITS[0].total_seconds())
    assert await worker.process() is ProcessOutcome.PROCESSED

    assert worker.answers == ["queued", "skipped_no_consent"]
    await _ended_as(t, "skipped_no_consent", attempts=2)
    await _one_run(t, "skipped_no_consent", received_at)


# --- At the same time as a person -----------------------------------------------------


@pytest.mark.parametrize(
    "meanwhile",
    [_withdraw, _withdraw_and_consent_again],
    ids=["withdrawn", "withdrawn and given again"],
)
async def test_a_withdrawal_that_is_committed_before_the_gate_is_asked_wins(
    t: TwoTenants, meanwhile: Happening
) -> None:
    await _on(t)
    received_at, _ = await _receive(t)

    # The worker's transaction is open already; it does not look at an
    # older state of the database because of that.
    async with _held_open(t, before_the_gate=True):
        await asyncio.wait_for(meanwhile(t), LIMIT)

    await _ended_as(t, "skipped_no_consent")
    await _one_run(t, "skipped_no_consent", received_at)


@pytest.mark.parametrize("change", [_withdraw, _disable], ids=["withdraw", "disable"])
@pytest.mark.parametrize("reviews", ["on", "off"])
async def test_a_person_never_waits_for_an_event_and_is_never_told_to_try_again(
    t: TwoTenants, change: Happening, reviews: str
) -> None:
    await _give(t)
    if reviews == "on":
        await _enable(t)
    await _receive(t)

    async with _held_open(t):
        # The run is written, and its foreign keys hold the repository's
        # row: against a deletion, not against a change like these.
        assert await _is_held(t, "repositories", t.repo_a)

        # A ConflictError ("try again", 409) would fail the test here.
        await asyncio.wait_for(change(t), LIMIT)

    # The event was answered before the change; it ends as answered.
    result = "queued" if reviews == "on" else "skipped_reviews_off"
    await _ended_as(t, result)
    assert [run.status for run in await _runs(t)] == [result]

    # And "allowed" was nothing to keep: the next event is refused.
    await _receive(t, SECOND)
    await Worker(t).process(SECOND)
    refused = "skipped_no_consent" if change is _withdraw else "skipped_reviews_off"
    await _ended_as(t, refused, delivery_id=SECOND)
    assert [run.status for run in await _runs(t)] == [result, refused]


@pytest.mark.parametrize("reviews", ["on", "off"])
async def test_an_event_does_not_wait_for_a_withdrawal_that_is_not_committed_yet(
    t: TwoTenants, reviews: str
) -> None:
    await _give(t)
    if reviews == "on":
        await _enable(t)
    await _receive(t)
    await _receive(t, SECOND)
    proof = await proof_for(t.world.factory, t.alice, t.repo_a, t.world.clock())

    async with t.world.factory() as person, person.begin():
        grant = await t.world.authorizer().require_repo_access(
            person, t.alice, t.repo_a, Permission.ADMIN
        )
        assert await consents.withdraw_consent(
            person, grant, proof=proof, now=t.world.clock()
        )
        assert await _is_held(t, "repositories", t.repo_a)

        assert await Worker(t).process() is ProcessOutcome.PROCESSED

        # Not withdrawn yet, for anybody but her.
        result = "queued" if reviews == "on" else "skipped_reviews_off"
        await _ended_as(t, result)

    # Committed: from now on it counts.
    assert await Worker(t).process(SECOND) is ProcessOutcome.PROCESSED
    await _ended_as(t, "skipped_no_consent", delivery_id=SECOND)


# --- At the same time as an installation event ----------------------------------------


@pytest.mark.parametrize("kind", KINDS)
async def test_an_installation_event_during_a_pull_request_event_never_deadlocks(
    t: TwoTenants, kind: str
) -> None:
    received_at, _ = await _receive(t)

    async with _held_open(t) as pause:
        installation_event = asyncio.create_task(_event(t, kind))
        if kind == "transferred":
            # It is about another installation: it does not even wait.
            await asyncio.wait_for(installation_event, LIMIT)
        else:
            # It waits for the installation's row. It holds nothing the
            # pull request event still needs, so that one can finish.
            await _until_blocked_by(t, pause.pid)
            assert not installation_event.done()

    assert pause.outcome is ProcessOutcome.PROCESSED
    await asyncio.wait_for(installation_event, LIMIT)
    await _ended_as(t, "skipped_no_consent", attempts=1)
    # Under the installation the event named, also after a transfer.
    await _one_run(t, "skipped_no_consent", received_at)


@pytest.mark.parametrize("kind", KINDS)
async def test_a_pull_request_event_during_an_installation_event_never_deadlocks(
    t: TwoTenants, kind: str
) -> None:
    await _give(t)
    received_at, _ = await _receive(t)

    async with t.world.factory() as session, session.begin():
        await _event_in(session, t, kind)
        job = asyncio.create_task(Worker(t).process())
        if kind == "transferred":
            assert await job is ProcessOutcome.PROCESSED
        else:
            await _until_blocked_by(t, await _pid(session))
            assert not job.done()

    assert await job is ProcessOutcome.PROCESSED
    # Attempt 1: PostgreSQL did not have to break a deadlock.
    await _ended_as(t, "skipped_reviews_off", attempts=1)
    await _one_run(t, "skipped_reviews_off", received_at)

    # Once the installation event is through, its word counts.
    await _receive(t, SECOND)
    await Worker(t).process(SECOND)
    await _ended_as(t, "skipped_no_consent", delivery_id=SECOND)


@pytest.mark.parametrize("kind", KINDS)
async def test_everybody_at_once_ends_without_a_deadlock_and_in_one_run_each(
    t: TwoTenants, kind: str
) -> None:
    await _give(t)
    ids = [f"delivery-{number:04d}" for number in range(6)]
    for delivery_id in ids:
        await _receive(t, delivery_id)

    results = await asyncio.wait_for(
        asyncio.gather(
            *(Worker(t).process(delivery_id) for delivery_id in ids[:3]),
            _event(t, kind),
            _withdraw(t),
            *(Worker(t).process(delivery_id) for delivery_id in ids[3:]),
            return_exceptions=True,
        ),
        LIMIT,
    )

    # The person may meet the installation event ("try again", or "no such
    # repository"). Nothing else may fail: a deadlock would.
    failed = [r for r in results if isinstance(r, BaseException)]
    assert [r for r in failed if not isinstance(r, ConflictError | NotFoundError)] == []
    assert results.count(ProcessOutcome.PROCESSED) == len(ids)
    recorded = {run.delivery_id: run for run in await _runs(t)}
    assert len(recorded) == len(await _runs(t))
    first = await _installation_pk(t)
    for delivery_id in ids:
        row = await delivery(t.world.factory, delivery_id)
        assert (row.status, row.attempts, row.error_type) == ("processed", 1, None)
        run = recorded.get(delivery_id)
        if run is None:
            # Only a repository that has left has nowhere to be filed.
            assert (kind, row.result) == ("transferred", "skipped_no_consent")
        else:
            assert (run.status, run.installation_id) == (row.result, first)


async def test_a_late_event_of_the_former_owner_shows_the_new_one_nothing(
    t: TwoTenants,
) -> None:
    await _on(t)
    await _receive(t, "from-before")
    await _receive(t, "allowed-then")
    await _disable(t)
    await Worker(t).process("from-before")
    assert await _shown_to(t, t.alice) == ["from-before"]

    await _bob_takes_over(t)
    # Bob agrees and switches on: for his own events, not for Alice's.
    await t.world.consent().give(t.bob, t.repo_a, accepted_version="v1")
    await t.world.consent().enable_reviews(t.bob, t.repo_a)
    t.world.clock.advance(seconds=1)
    await _receive(t, "sent-late")
    for late in ("allowed-then", "sent-late"):
        await Worker(t).process(late)
        # The repository is not in the installation it names: no run, and
        # certainly no yes.
        await _ended_as(t, "skipped_no_consent", delivery_id=late)

    assert [run.delivery_id for run in await _runs(t)] == ["from-before"]
    assert await _shown_to(t, t.bob) == []
    with pytest.raises(NotFoundError):
        await _shown_to(t, t.alice)

    # An event under his own installation is his.
    await _receive(t, "bobs-own", installation_id=OTHER_INSTALLATION_ID)
    await Worker(t).process("bobs-own")
    await _ended_as(t, "queued", delivery_id="bobs-own")
    assert await _shown_to(t, t.bob) == ["bobs-own"]


async def test_a_run_that_is_committed_after_the_transfer_stays_the_former_owners(
    t: TwoTenants,
) -> None:
    await _receive(t)

    # The run is written, the repository changes hands, the run is
    # committed: the closest the two can get.
    async with _held_open(t):
        await asyncio.wait_for(_bob_takes_over(t), LIMIT)

    (run,) = await _runs(t)
    assert run.installation_id == await _installation_pk(t)
    assert run.installation_id != await _installation_pk(t, OTHER_INSTALLATION_ID)
    assert await _shown_to(t, t.bob) == []
