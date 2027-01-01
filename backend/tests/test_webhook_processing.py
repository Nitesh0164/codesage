"""Processing recorded deliveries, against real PostgreSQL: attempts,
retries, crashes, two jobs for one delivery, and the recovery sweep.

The clock is a test clock that only moves when a test moves it. "A crash"
is simulated the way it reaches the code: the job is cancelled in the
middle (``CancelledError``), so nothing after that point runs and the
database rolls the open transaction back.
"""

import asyncio
import io
import json
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import configure_logging
from app.github.webhook_events import WebhookEnvelope
from app.models import Installation
from app.services import webhook_processing
from app.services.installations import InstallationSyncService
from app.services.pull_requests import PullRequestIntake
from app.services.review_quota import QuotaDefaults
from app.services.webhook_deliveries import (
    FINAL_ATTEMPT_GRACE,
    MAX_ATTEMPTS,
    QUEUE_TTL,
    RETENTION,
    RETRY_WAITS,
)
from app.services.webhook_processing import (
    DeliveryHandler,
    ProcessOutcome,
    WebhookProcessor,
    build_handlers,
)
from support.deliveries import (
    LEAK_MARKER,
    T0,
    MovableClock,
    SessionFactory,
    all_deliveries,
    body,
    change,
    delivery,
    finish,
    record,
)
from support.installations import (
    INSTALLATION_ID,
    LOGIN_MARKER,
    REPO_A,
    REPO_NAME_MARKER,
    RecordingTokenCache,
    at,
    installation_payload,
    installation_row,
)

ID = "delivery-0001"


class Handler:
    """A handler that records its calls and can be told to fail."""

    def __init__(self) -> None:
        self.calls: list[tuple[WebhookEnvelope, dict[str, Any]]] = []
        self.error: BaseException | None = None
        self.result = "applied"

    async def __call__(
        self, session: AsyncSession, envelope: WebhookEnvelope, payload: dict[str, Any]
    ) -> str:
        self.calls.append((envelope, payload))
        # Proof for the "one transaction" tests: something the handler wrote.
        await session.execute(
            text(
                "INSERT INTO installations (github_installation_id, account_id, "
                "account_login, account_type, repository_selection, "
                "github_updated_at) VALUES (:id, 1, 'x', 'User', 'all', now()) "
                "ON CONFLICT DO NOTHING"
            ),
            {"id": 1000 + len(self.calls)},
        )
        if self.error is not None:
            raise self.error
        return self.result


@pytest.fixture
def clock() -> MovableClock:
    return MovableClock(T0)


@pytest.fixture
def handler() -> Handler:
    return Handler()


def _processor(
    sessions: SessionFactory,
    clock: MovableClock,
    handlers: dict[str, DeliveryHandler],
) -> WebhookProcessor:
    return WebhookProcessor(sessions, handlers, clock=clock)


@pytest.fixture
def processor(
    session_factory: SessionFactory, clock: MovableClock, handler: Handler
) -> WebhookProcessor:
    return _processor(session_factory, clock, {"pull_request": handler})


async def _handler_writes(sessions: SessionFactory) -> int:
    async with sessions() as session:
        return int(
            (
                await session.execute(text("SELECT count(*) FROM installations"))
            ).scalar_one()
        )


class Queue:
    def __init__(self) -> None:
        self.ids: list[str] = []
        self.fail = False

    async def enqueue(self, delivery_id: str) -> bool:
        if self.fail:
            raise ConnectionError("redis is down")
        self.ids.append(delivery_id)
        return True


# --- One successful attempt ------------------------------------------------------


async def test_delivery_is_processed_and_its_payload_removed(
    session_factory: SessionFactory,
    processor: WebhookProcessor,
    handler: Handler,
    clock: MovableClock,
) -> None:
    await record(session_factory, raw_body=body(number=7))
    clock.advance(timedelta(seconds=3))

    outcome = await processor.process(ID)

    assert outcome is ProcessOutcome.PROCESSED
    ((envelope, payload),) = handler.calls
    # The handler gets the label of the delivery and the parsed payload.
    assert envelope.model_dump() == {
        "delivery_id": ID,
        "event": "pull_request",
        "action": "opened",
        "installation_id": 4242,
        "repository_id": 777,
        "received_at": T0,
        # Nothing was authorized for a repository nobody has heard of.
        "authorized_consent_id": None,
        "authorized_switch_on_number": None,
    }
    assert payload["number"] == 7
    row = await delivery(session_factory)
    assert (row.status, row.result, row.attempts) == ("processed", "applied", 1)
    assert row.payload is None
    assert row.next_attempt_at is None
    assert row.last_attempt_at == T0 + timedelta(seconds=3)
    assert row.finished_at == T0 + timedelta(seconds=3)
    assert row.error_type is None


async def test_processed_delivery_is_never_processed_again(
    session_factory: SessionFactory, processor: WebhookProcessor, handler: Handler
) -> None:
    await record(session_factory)
    await processor.process(ID)
    before = await all_deliveries(session_factory)

    # A second job for the same delivery: arq ran it twice, or the sweep
    # queued it at the wrong moment.
    outcome = await processor.process(ID)

    assert outcome is ProcessOutcome.SKIPPED
    assert len(handler.calls) == 1
    assert await all_deliveries(session_factory) == before


async def test_job_for_an_unknown_delivery_does_nothing(
    processor: WebhookProcessor, handler: Handler
) -> None:
    assert await processor.process("never-recorded") is ProcessOutcome.SKIPPED
    assert handler.calls == []


async def test_event_without_a_handler_is_processed_as_no_handler(
    session_factory: SessionFactory, clock: MovableClock
) -> None:
    await record(session_factory)

    outcome = await _processor(session_factory, clock, {}).process(ID)

    assert outcome is ProcessOutcome.PROCESSED
    row = await delivery(session_factory)
    assert (row.status, row.result, row.payload) == ("processed", "no_handler", None)


@pytest.mark.parametrize("stored", [b"[1, 2, 3]", b"not json", b'"text"', b"\xff"])
async def test_stored_payload_that_is_not_a_json_object_is_not_retried(
    session_factory: SessionFactory,
    processor: WebhookProcessor,
    handler: Handler,
    stored: bytes,
) -> None:
    await record(session_factory, raw_body=stored)

    outcome = await processor.process(ID)

    # The same bytes would fail the same way on every attempt.
    assert outcome is ProcessOutcome.PROCESSED
    assert handler.calls == []
    row = await delivery(session_factory)
    assert (row.status, row.result, row.attempts) == ("processed", "invalid_payload", 1)


async def test_result_word_is_cut_to_the_width_of_its_column(
    session_factory: SessionFactory, processor: WebhookProcessor, handler: Handler
) -> None:
    handler.result = "r" * 80
    await record(session_factory)

    await processor.process(ID)

    assert (await delivery(session_factory)).result == "r" * 32


# --- Transactional processing ---------------------------------------------------


async def test_handler_changes_and_the_processed_mark_are_committed_together(
    committing_sessions: SessionFactory, clock: MovableClock, handler: Handler
) -> None:
    seen: list[tuple[str, int]] = []

    async def watching(
        session: AsyncSession, envelope: WebhookEnvelope, payload: dict[str, Any]
    ) -> str:
        result = await handler(session, envelope, payload)
        # Another connection, while the handler's transaction is open: it
        # sees neither the handler's write nor a "processed" status.
        status = (await delivery(committing_sessions)).status
        seen.append((status, await _handler_writes(committing_sessions)))
        return result

    await record(committing_sessions)

    await _processor(committing_sessions, clock, {"pull_request": watching}).process(ID)

    assert seen == [("queued", 0)]
    assert (await delivery(committing_sessions)).status == "processed"
    assert await _handler_writes(committing_sessions) == 1


async def test_failing_handler_leaves_nothing_behind_but_a_counted_attempt(
    committing_sessions: SessionFactory, clock: MovableClock, handler: Handler
) -> None:
    handler.error = RuntimeError(f"could not apply {LEAK_MARKER}")
    raw = body()
    await record(committing_sessions, raw_body=raw)

    outcome = await _processor(
        committing_sessions, clock, {"pull_request": handler}
    ).process(ID)

    assert outcome is ProcessOutcome.FAILED
    # What the handler wrote before it failed is gone.
    assert await _handler_writes(committing_sessions) == 0
    row = await delivery(committing_sessions)
    assert (row.status, row.result, row.attempts) == ("queued", None, 1)
    # The payload stays for the next attempt, which is due after the wait.
    assert bytes(row.payload) == raw
    assert row.next_attempt_at == T0 + RETRY_WAITS[0]
    # The class of the error, never its message.
    assert row.error_type == "RuntimeError"


async def test_failed_delivery_is_retried_after_the_wait_and_not_before(
    committing_sessions: SessionFactory, clock: MovableClock, handler: Handler
) -> None:
    processor = _processor(committing_sessions, clock, {"pull_request": handler})
    handler.error = ConnectionError("down")
    await record(committing_sessions)
    await processor.process(ID)
    handler.error = None

    clock.advance(RETRY_WAITS[0] - timedelta(seconds=1))
    too_early = await processor.process(ID)
    clock.advance(timedelta(seconds=1))
    in_time = await processor.process(ID)

    assert (too_early, in_time) == (ProcessOutcome.SKIPPED, ProcessOutcome.PROCESSED)
    row = await delivery(committing_sessions)
    # The early job counted no attempt.
    assert (row.status, row.attempts, row.payload) == ("processed", 2, None)
    # The last failure stays readable after the success.
    assert row.error_type == "ConnectionError"
    assert await _handler_writes(committing_sessions) == 1


async def test_delivery_is_given_up_after_the_last_attempt(
    committing_sessions: SessionFactory, clock: MovableClock, handler: Handler
) -> None:
    processor = _processor(committing_sessions, clock, {"pull_request": handler})
    handler.error = ValueError("always")
    await record(committing_sessions)

    outcomes = []
    due_times = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        outcomes.append(await processor.process(ID))
        row = await delivery(committing_sessions)
        assert row.attempts == attempt
        if row.next_attempt_at is not None:
            due_times.append(row.next_attempt_at - clock.now)
            clock.now = row.next_attempt_at

    assert outcomes == [ProcessOutcome.FAILED] * 4 + [ProcessOutcome.DEAD]
    # 30 seconds, 2 minutes, 10 minutes, 1 hour.
    assert due_times == list(RETRY_WAITS)
    row = await delivery(committing_sessions)
    assert (row.status, row.result) == ("dead", "attempts_exhausted")
    assert (row.payload, row.next_attempt_at) == (None, None)
    assert row.finished_at == clock.now
    assert row.error_type == "ValueError"
    # And it stays dead: another job starts nothing.
    clock.advance(timedelta(days=1))
    assert await processor.process(ID) is ProcessOutcome.SKIPPED
    assert len(handler.calls) == MAX_ATTEMPTS


# --- Two jobs for one delivery -------------------------------------------------


async def test_simultaneous_jobs_for_one_delivery_run_the_handler_once(
    committing_sessions: SessionFactory, clock: MovableClock, handler: Handler
) -> None:
    processor = _processor(committing_sessions, clock, {"pull_request": handler})
    await record(committing_sessions)

    outcomes = await asyncio.gather(*(processor.process(ID) for _ in range(8)))

    assert sorted(outcomes) == [ProcessOutcome.PROCESSED] + [ProcessOutcome.SKIPPED] * 7
    assert len(handler.calls) == 1
    # The seven jobs that came second used up no attempt.
    assert (await delivery(committing_sessions)).attempts == 1


async def test_second_job_during_a_running_attempt_costs_no_attempt(
    committing_sessions: SessionFactory, clock: MovableClock
) -> None:
    inside = asyncio.Event()
    release = asyncio.Event()

    async def slow(
        session: AsyncSession, envelope: WebhookEnvelope, payload: dict[str, Any]
    ) -> str:
        inside.set()
        await release.wait()
        raise ConnectionError("the first attempt fails in the end")

    processor = _processor(committing_sessions, clock, {"pull_request": slow})
    await record(committing_sessions)

    first = asyncio.create_task(processor.process(ID))
    await inside.wait()
    # While the first attempt is inside the handler, two more jobs arrive.
    # Even with the clock far ahead (the delivery would be "due" again),
    # the row is locked by the running attempt.
    during = [await processor.process(ID)]
    clock.advance(timedelta(hours=2))
    during.append(await processor.process(ID))
    clock.advance(-timedelta(hours=2))
    release.set()

    assert await first is ProcessOutcome.FAILED
    assert during == [ProcessOutcome.SKIPPED, ProcessOutcome.SKIPPED]
    row = await delivery(committing_sessions)
    # One attempt was made, so four are left.
    assert (row.status, row.attempts) == ("queued", 1)


async def test_attempt_that_was_overtaken_must_not_touch_the_delivery(
    committing_sessions: SessionFactory, clock: MovableClock, handler: Handler
) -> None:
    # The two steps of an attempt, taken apart on purpose: attempt 1 starts,
    # stalls for longer than its wait, attempt 2 starts and finishes. When
    # attempt 1 wakes up it holds an outdated attempt number.
    processor = _processor(committing_sessions, clock, {"pull_request": handler})
    await record(committing_sessions)
    stalled = await processor._start_attempt(ID)
    assert stalled is not None
    row_id, attempt = stalled

    clock.advance(RETRY_WAITS[0])
    assert await processor.process(ID) is ProcessOutcome.PROCESSED

    assert await processor._run_attempt(row_id, attempt) is None
    assert await processor._note_failure(row_id, attempt, "TimeoutError") is False
    row = await delivery(committing_sessions)
    assert (row.status, row.attempts, row.error_type) == ("processed", 2, None)
    assert len(handler.calls) == 1


async def test_job_whose_attempt_was_overtaken_between_its_steps_is_skipped(
    committing_sessions: SessionFactory,
    clock: MovableClock,
    handler: Handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    processor = _processor(committing_sessions, clock, {"pull_request": handler})
    await record(committing_sessions)
    run_attempt = processor._run_attempt

    async def overtaken(row_id: int, attempt: int) -> Any:
        # Between the two steps of this job a newer attempt starts.
        clock.advance(RETRY_WAITS[0])
        assert await processor._start_attempt(ID) is not None
        return await run_attempt(row_id, attempt)

    monkeypatch.setattr(processor, "_run_attempt", overtaken)

    assert await processor.process(ID) is ProcessOutcome.SKIPPED
    # The overtaken job ran no handler and finished nothing.
    assert handler.calls == []
    row = await delivery(committing_sessions)
    assert (row.status, row.attempts) == ("queued", 2)


async def test_failure_note_of_an_overtaken_attempt_is_dropped(
    committing_sessions: SessionFactory, clock: MovableClock, handler: Handler
) -> None:
    processor = _processor(committing_sessions, clock, {"pull_request": handler})
    await record(committing_sessions)
    first = await processor._start_attempt(ID)
    clock.advance(RETRY_WAITS[0])
    second = await processor._start_attempt(ID)
    assert first is not None
    assert second is not None

    # Attempt 1 reports its failure while attempt 2 is the current one.
    assert await processor._note_failure(first[0], first[1], "LateError") is False

    row = await delivery(committing_sessions)
    assert (row.attempts, row.error_type) == (2, None)


# --- Worker crashes ----------------------------------------------------------


async def test_worker_that_dies_inside_the_handler_loses_nothing(
    committing_sessions: SessionFactory, clock: MovableClock, handler: Handler
) -> None:
    processor = _processor(committing_sessions, clock, {"pull_request": handler})
    raw = body()
    await record(committing_sessions, raw_body=raw)
    handler.error = asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await processor.process(ID)

    # Rolled back by the database: no handler write, still waiting, payload
    # intact. The attempt was counted before the handler started.
    assert await _handler_writes(committing_sessions) == 0
    row = await delivery(committing_sessions)
    assert (row.status, row.attempts, row.error_type) == ("queued", 1, None)
    assert bytes(row.payload) == raw

    # A restarted worker: its sweep queues the delivery once it is due.
    handler.error = None
    queue = Queue()
    assert (await processor.recover(queue.enqueue)).due == 0
    clock.advance(RETRY_WAITS[0])
    report = await processor.recover(queue.enqueue)
    assert (report.due, report.queued, queue.ids) == (1, 1, [ID])

    assert await processor.process(ID) is ProcessOutcome.PROCESSED
    row = await delivery(committing_sessions)
    assert (row.status, row.attempts, row.payload) == ("processed", 2, None)
    assert await _handler_writes(committing_sessions) == 1


async def test_worker_that_dies_between_the_two_steps_loses_nothing(
    committing_sessions: SessionFactory,
    clock: MovableClock,
    handler: Handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    processor = _processor(committing_sessions, clock, {"pull_request": handler})
    await record(committing_sessions)

    async def dies(*args: Any, **kwargs: Any) -> None:
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(processor, "_run_attempt", dies)
        with pytest.raises(asyncio.CancelledError):
            await processor.process(ID)

    row = await delivery(committing_sessions)
    assert (row.status, row.attempts, row.payload is not None) == ("queued", 1, True)
    clock.advance(RETRY_WAITS[0])
    assert await processor.process(ID) is ProcessOutcome.PROCESSED
    assert len(handler.calls) == 1


async def test_delivery_that_kills_the_worker_every_time_is_given_up(
    committing_sessions: SessionFactory, clock: MovableClock, handler: Handler
) -> None:
    # A "poison" delivery. Because the attempt is counted BEFORE the handler
    # runs, it cannot be retried for ever.
    processor = _processor(committing_sessions, clock, {"pull_request": handler})
    handler.error = asyncio.CancelledError()
    await record(committing_sessions)
    queue = Queue()

    for _ in range(MAX_ATTEMPTS):
        with pytest.raises(asyncio.CancelledError):
            await processor.process(ID)
        clock.now = (await delivery(committing_sessions)).next_attempt_at

    # Out of attempts, and the time for the last one is over.
    assert await processor.process(ID) is ProcessOutcome.SKIPPED
    report = await processor.recover(queue.enqueue)

    assert (report.given_up, report.due, queue.ids) == (1, 0, [])
    row = await delivery(committing_sessions)
    assert (row.status, row.result, row.attempts) == ("dead", "attempts_exhausted", 5)
    assert row.payload is None
    assert len(handler.calls) == MAX_ATTEMPTS


async def test_last_attempt_is_not_given_up_while_it_may_still_run(
    committing_sessions: SessionFactory, clock: MovableClock, handler: Handler
) -> None:
    processor = _processor(committing_sessions, clock, {"pull_request": handler})
    await record(committing_sessions)
    await change(committing_sessions, ID, "attempts = 4")
    assert await processor._start_attempt(ID) is not None  # the fifth

    clock.advance(FINAL_ATTEMPT_GRACE - timedelta(seconds=1))
    early = await processor.recover(Queue().enqueue)
    clock.advance(timedelta(seconds=1))
    late = await processor.recover(Queue().enqueue)

    assert (early.given_up, late.given_up) == (0, 1)


# --- Recovery sweep ---------------------------------------------------------------


async def test_sweep_queues_every_due_delivery_and_nothing_else(
    session_factory: SessionFactory, processor: WebhookProcessor, clock: MovableClock
) -> None:
    for name in ("due-1", "due-2", "waits", "done"):
        await record(session_factory, name)
    await change(
        session_factory, "waits", "next_attempt_at = :t", t=T0 + timedelta(minutes=5)
    )
    await finish(session_factory, "done")
    queue = Queue()

    report = await processor.recover(queue.enqueue)

    assert queue.ids == ["due-1", "due-2"]
    assert (report.given_up, report.purged, report.due, report.queued) == (0, 0, 2, 2)


async def test_sweep_survives_a_queue_that_is_down(
    session_factory: SessionFactory, processor: WebhookProcessor
) -> None:
    await record(session_factory, "due-1")
    await record(session_factory, "due-2")
    queue = Queue()
    queue.fail = True

    report = await processor.recover(queue.enqueue)

    # Nothing queued, nothing lost: both are still due for the next sweep.
    assert (report.due, report.queued) == (2, 0)
    queue.fail = False
    assert (await processor.recover(queue.enqueue)).queued == 2


async def test_sweep_counts_a_job_that_is_already_waiting_as_not_queued(
    session_factory: SessionFactory, processor: WebhookProcessor
) -> None:
    await record(session_factory)

    async def already_waiting(delivery_id: str) -> bool:
        return False

    report = await processor.recover(already_waiting)

    assert (report.due, report.queued) == (1, 0)


async def test_delivery_nobody_processed_in_24_hours_is_given_up(
    session_factory: SessionFactory,
    processor: WebhookProcessor,
    handler: Handler,
    clock: MovableClock,
) -> None:
    await record(session_factory)
    queue = Queue()

    clock.advance(QUEUE_TTL - timedelta(seconds=1))
    assert (await processor.recover(queue.enqueue)).given_up == 0
    assert (await delivery(session_factory)).payload is not None

    clock.advance(timedelta(seconds=1))
    # A job that arrives now does not start an expired delivery ...
    assert await processor.process(ID) is ProcessOutcome.SKIPPED
    # ... and the sweep gives it up and removes the payload.
    report = await processor.recover(queue.enqueue)

    assert report.given_up == 1
    row = await delivery(session_factory)
    assert (row.status, row.result, row.attempts) == ("dead", "expired", 0)
    assert (row.payload, row.next_attempt_at) == (None, None)
    assert row.finished_at == clock.now
    assert handler.calls == []
    # Not queued again, now or later.
    assert ID not in queue.ids[1:]
    clock.advance(timedelta(days=2))
    assert (await processor.recover(Queue().enqueue)).due == 0


async def test_no_waiting_delivery_keeps_its_payload_past_the_limit(
    session_factory: SessionFactory, processor: WebhookProcessor, clock: MovableClock
) -> None:
    # Whatever state a waiting delivery is in (never tried, failed once,
    # waiting for a late retry), one sweep after 24 hours leaves no payload.
    for name in ("never-tried", "failed-once", "retry-far-away"):
        await record(session_factory, name)
    await change(session_factory, "failed-once", "attempts = 1")
    await change(
        session_factory,
        "retry-far-away",
        "attempts = 4, next_attempt_at = :t",
        t=T0 + timedelta(days=3),
    )

    clock.advance(QUEUE_TTL)
    report = await processor.recover(Queue().enqueue)

    assert report.given_up == 3
    rows = await all_deliveries(session_factory)
    assert [(r.status, r.result, r.payload) for r in rows] == [
        ("dead", "expired", None)
    ] * 3


async def test_sweep_deletes_finished_rows_after_the_retention_time(
    session_factory: SessionFactory, processor: WebhookProcessor, clock: MovableClock
) -> None:
    await record(session_factory, "old")
    await record(session_factory, "recent", received_at=T0 + timedelta(days=20))
    await finish(session_factory, "old")
    await finish(session_factory, "recent")

    clock.advance(RETENTION + timedelta(seconds=1))
    report = await processor.recover(Queue().enqueue)

    assert report.purged == 1
    assert [r.delivery_id for r in await all_deliveries(session_factory)] == ["recent"]


async def test_sweep_with_nothing_to_do_reports_zeros_and_logs_nothing(
    processor: WebhookProcessor,
) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    report = await processor.recover(Queue().enqueue)

    assert (report.given_up, report.purged, report.due, report.queued) == (0, 0, 0, 0)
    assert buffer.getvalue() == ""


# --- Installation events and the token cache ----------------------------------


def _installation_body(action: str, minute: float) -> bytes:
    return json.dumps(installation_payload(action, at(minute), (REPO_A,))).encode()


async def _record_installation_event(
    sessions: SessionFactory, delivery_id: str, action: str, minute: float
) -> None:
    await record(
        sessions,
        delivery_id,
        _installation_body(action, minute),
        event="installation",
        action=action,
        installation_id=INSTALLATION_ID,
        repository_id=None,
        received_at=at(minute),
    )


def _sync_processor(
    sessions: SessionFactory, clock: MovableClock, tokens: RecordingTokenCache
) -> WebhookProcessor:
    sync = InstallationSyncService(tokens, clock=clock)
    handlers = build_handlers(
        sync, PullRequestIntake(text_version="v1", quota=QuotaDefaults(10, 30))
    )
    return WebhookProcessor(sessions, handlers, clock=clock)


async def test_cached_tokens_are_dropped_before_the_event_is_committed(
    committing_sessions: SessionFactory,
) -> None:
    seen: list[Any] = []

    class Inspecting(RecordingTokenCache):
        async def delete_installation(self, installation_id: int) -> int:
            # Another connection sees committed data only: at the moment
            # the cache is cleared, the suspension is not committed yet.
            row = await installation_row(committing_sessions, installation_id)
            seen.append(row.suspended_at if row else "no row")
            return await super().delete_installation(installation_id)

    clock = MovableClock(at(600))
    tokens = Inspecting()
    processor = _sync_processor(committing_sessions, clock, tokens)
    await _record_installation_event(committing_sessions, "created", "created", 1)
    await _record_installation_event(committing_sessions, "suspend", "suspend", 2)
    await processor.process("created")

    assert await processor.process("suspend") is ProcessOutcome.PROCESSED

    assert seen == [None]
    assert tokens.dropped == [INSTALLATION_ID]
    row = await installation_row(committing_sessions)
    assert row is not None
    assert row.suspended_at is not None


async def test_unreachable_cache_rolls_the_event_back_and_retries_it(
    committing_sessions: SessionFactory,
) -> None:
    # The race this prevents: the database says "suspended" while Redis
    # still hands out the old token, with nobody left to clean it up.
    clock = MovableClock(at(600))
    tokens = RecordingTokenCache()
    processor = _sync_processor(committing_sessions, clock, tokens)
    await _record_installation_event(committing_sessions, "created", "created", 1)
    await _record_installation_event(committing_sessions, "suspend", "suspend", 2)
    await processor.process("created")
    tokens.fail = True

    outcome = await processor.process("suspend")

    assert outcome is ProcessOutcome.FAILED
    row = await installation_row(committing_sessions)
    assert row is not None
    # Neither half happened.
    assert row.suspended_at is None
    assert tokens.dropped == []
    waiting = await delivery(committing_sessions, "suspend")
    assert (waiting.status, waiting.attempts) == ("queued", 1)
    assert waiting.error_type == "ConnectionError"

    # Redis is back: the retry does both halves.
    tokens.fail = False
    clock.advance(RETRY_WAITS[0])
    assert await processor.process("suspend") is ProcessOutcome.PROCESSED
    row = await installation_row(committing_sessions)
    assert row is not None
    assert row.suspended_at is not None
    assert tokens.dropped == [INSTALLATION_ID]
    done = await delivery(committing_sessions, "suspend")
    assert (done.status, done.result, done.attempts) == ("processed", "applied", 2)


async def test_two_events_of_one_installation_at_once_end_in_the_right_state(
    committing_sessions: SessionFactory,
) -> None:
    # "suspend" (minute 2) and the later "unsuspend" (minute 3), processed
    # by two jobs at the same moment, in both possible orders.
    for round_number in range(6):
        clock = MovableClock(at(600))
        tokens = RecordingTokenCache()
        processor = _sync_processor(committing_sessions, clock, tokens)
        prefix = f"round-{round_number}"
        installation_id = INSTALLATION_ID + round_number
        for name, action, minute in (
            ("created", "created", 1),
            ("suspend", "suspend", 2),
            ("unsuspend", "unsuspend", 3),
        ):
            raw = json.dumps(
                installation_payload(
                    action, at(minute), (), installation_id=installation_id
                )
            ).encode()
            await record(
                committing_sessions,
                f"{prefix}-{name}",
                raw,
                event="installation",
                action=action,
                installation_id=installation_id,
                repository_id=None,
                received_at=at(minute),
            )
        await processor.process(f"{prefix}-created")

        order = (
            ("suspend", "unsuspend") if round_number % 2 else ("unsuspend", "suspend")
        )
        outcomes = await asyncio.gather(
            *(processor.process(f"{prefix}-{name}") for name in order)
        )

        assert outcomes == [ProcessOutcome.PROCESSED] * 2
        row = await installation_row(committing_sessions, installation_id)
        assert row is not None
        # The newer event wins, whichever job got the row first.
        assert row.suspended_at is None, round_number
        # The suspension dropped the tokens in either order.
        assert tokens.dropped == [installation_id]


# --- Logs ------------------------------------------------------------------------


async def test_logs_name_ids_and_outcomes_and_never_payload_or_names(
    committing_sessions: SessionFactory,
) -> None:
    buffer = io.StringIO()
    configure_logging("DEBUG", "json", stream=buffer)
    clock = MovableClock(at(600))
    tokens = RecordingTokenCache()
    processor = _sync_processor(committing_sessions, clock, tokens)
    await _record_installation_event(committing_sessions, "ok", "created", 1)
    await _record_installation_event(committing_sessions, "fails", "suspend", 2)
    await record(committing_sessions, "expires", received_at=at(600) - QUEUE_TTL)

    await processor.process("ok")
    tokens.fail = True
    await processor.process("fails")
    await processor.process("never-recorded")
    await processor.recover(Queue().enqueue)

    logged = buffer.getvalue()
    lines = [json.loads(line) for line in logged.splitlines()]
    by_event = {line["event"]: line for line in lines}
    assert by_event["webhook_job_finished"]["delivery_id"] == "ok"
    assert by_event["webhook_job_finished"]["result"] == "applied"
    assert by_event["webhook_job_finished"]["attempt"] == 1
    assert by_event["webhook_job_finished"]["installation_id"] == INSTALLATION_ID
    failed = by_event["webhook_job_failed"]
    assert (failed["error_type"], failed["attempt"], failed["will_retry"]) == (
        "ConnectionError",
        1,
        True,
    )
    assert by_event["webhook_job_skipped"]["delivery_id"] == "never-recorded"
    given_up = by_event["webhook_delivery_given_up"]
    assert (given_up["delivery_id"], given_up["result"]) == ("expires", "expired")
    assert by_event["webhook_recovery"]["given_up"] == 1
    # No payload content, no account name, no repository name.
    for marker in (LEAK_MARKER, LOGIN_MARKER, REPO_NAME_MARKER):
        assert marker not in logged
    # And nothing of it in the delivery rows that are finished.
    for row in await all_deliveries(committing_sessions):
        if row.status != "queued":
            assert row.payload is None
        stored = " ".join(
            str(value) for value in tuple(row) if value is not row.payload
        )
        assert LEAK_MARKER not in stored
        assert LOGIN_MARKER not in stored


async def test_error_message_of_a_handler_is_stored_and_logged_nowhere(
    committing_sessions: SessionFactory, clock: MovableClock, handler: Handler
) -> None:
    buffer = io.StringIO()
    configure_logging("DEBUG", "json", stream=buffer)
    handler.error = RuntimeError(f"bad value {LEAK_MARKER}")
    processor = _processor(committing_sessions, clock, {"pull_request": handler})
    await record(committing_sessions, raw_body=b'{"action": "opened"}')

    await processor.process(ID)

    row = await delivery(committing_sessions)
    assert row.error_type == "RuntimeError"
    assert LEAK_MARKER not in buffer.getvalue()
    assert LEAK_MARKER not in " ".join(str(value) for value in tuple(row))


def test_handlers_exist_for_the_installation_and_pull_request_events_only() -> None:
    intake = PullRequestIntake(text_version="v1", quota=QuotaDefaults(10, 30))
    handlers = build_handlers(InstallationSyncService(RecordingTokenCache()), intake)

    assert set(handlers) == {
        "installation",
        "installation_repositories",
        "github_app_authorization",
        "pull_request",
    }
    assert handlers["pull_request"] == intake.on_pull_request
    # Still the word for an event without a handler, should one be recorded.
    assert webhook_processing.RESULT_NO_HANDLER == "no_handler"
    assert Installation.__tablename__ == "installations"
