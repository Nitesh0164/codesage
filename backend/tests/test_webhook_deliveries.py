"""The durable record of webhook deliveries, against real PostgreSQL.

First the intake (what an arrival does to the table), then the queries the
worker uses, then the rules the database enforces by itself.
"""

import asyncio
import hashlib
import inspect
from datetime import timedelta
from typing import Any

import pytest
import sqlalchemy
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.jobs.worker import JOB_TIMEOUT_SECONDS
from app.repositories import webhook_deliveries as store
from app.repositories.context import SystemContext
from app.services import webhook_deliveries as rules
from app.services.webhook_deliveries import (
    FINAL_ATTEMPT_GRACE,
    MAX_ATTEMPTS,
    QUEUE_TTL,
    RETENTION,
    RETRY_WAITS,
    DeliveryReports,
    IntakeOutcome,
    payload_fingerprint,
    wait_after_attempt,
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

TEST = SystemContext("test")


def later(**kwargs: float) -> Any:
    return T0 + timedelta(**kwargs)


# --- Intake: the first arrival --------------------------------------------------


async def test_first_arrival_stores_a_waiting_delivery_with_its_payload(
    session_factory: SessionFactory,
) -> None:
    raw = body()

    outcome = await record(session_factory, raw_body=raw)

    assert outcome is IntakeOutcome.NEW
    row = await delivery(session_factory)
    assert (row.event, row.action) == ("pull_request", "opened")
    assert (row.github_installation_id, row.github_repository_id) == (4242, 777)
    assert (row.status, row.result, row.attempts) == ("queued", None, 0)
    # The exact bytes, their fingerprint and their size.
    assert bytes(row.payload) == raw
    assert row.payload_sha256 == hashlib.sha256(raw).hexdigest()
    assert row.body_bytes == len(raw)
    # Due at once, given up after 24 hours.
    assert row.received_at == T0
    assert row.next_attempt_at == T0
    assert row.expires_at == T0 + timedelta(hours=24)
    assert (row.finished_at, row.error_type) == (None, None)
    assert (row.conflict_count, row.requeue_count) == (0, 0)


def test_fingerprint_is_the_sha256_of_the_body() -> None:
    assert payload_fingerprint(b"abc") == hashlib.sha256(b"abc").hexdigest()
    assert len(payload_fingerprint(b"")) == 64
    assert payload_fingerprint(b"abc") != payload_fingerprint(b"abd")


# --- Intake: the same id again --------------------------------------------------


async def test_same_id_and_body_is_a_duplicate_and_changes_nothing(
    session_factory: SessionFactory,
) -> None:
    await record(session_factory)
    before = await all_deliveries(session_factory)

    # A later arrival: nothing of it is stored, not even its time.
    outcome = await record(session_factory, received_at=later(hours=2))

    assert outcome is IntakeOutcome.DUPLICATE
    after = await all_deliveries(session_factory)
    assert [tuple(r)[:-1] for r in after] == [tuple(r)[:-1] for r in before]


async def test_duplicate_of_a_processed_delivery_does_not_bring_the_payload_back(
    session_factory: SessionFactory,
) -> None:
    await record(session_factory)
    await finish(session_factory, "delivery-0001")

    outcome = await record(session_factory, received_at=later(hours=1))

    assert outcome is IntakeOutcome.DUPLICATE
    row = await delivery(session_factory)
    assert (row.status, row.payload) == ("processed", None)


async def test_same_id_with_another_body_is_a_conflict(
    session_factory: SessionFactory,
) -> None:
    original = body()
    await record(session_factory, raw_body=original)

    outcome = await record(session_factory, raw_body=body(action="closed"))

    assert outcome is IntakeOutcome.CONFLICT
    row = await delivery(session_factory)
    # Counted, and otherwise exactly as the first arrival left it.
    assert row.conflict_count == 1
    assert bytes(row.payload) == original
    assert row.payload_sha256 == payload_fingerprint(original)
    assert (row.status, row.attempts) == ("queued", 0)


async def test_conflict_is_detected_after_the_payload_is_gone(
    session_factory: SessionFactory,
) -> None:
    # The fingerprint outlives the payload: a processed delivery still
    # knows what its body was.
    await record(session_factory)
    await finish(session_factory, "delivery-0001")

    outcome = await record(session_factory, raw_body=body(action="closed"))

    assert outcome is IntakeOutcome.CONFLICT
    row = await delivery(session_factory)
    assert (row.status, row.payload, row.conflict_count) == ("processed", None, 1)


async def test_same_body_under_another_event_name_is_a_conflict(
    session_factory: SessionFactory,
) -> None:
    await record(session_factory, event="pull_request")

    outcome = await record(session_factory, event="installation")

    assert outcome is IntakeOutcome.CONFLICT
    assert (await delivery(session_factory)).event == "pull_request"


async def test_redelivery_of_a_dead_delivery_starts_it_afresh(
    session_factory: SessionFactory,
) -> None:
    raw = body()
    await record(session_factory, raw_body=raw)
    await change(
        session_factory, "delivery-0001", "attempts = 5, error_type = 'ValueError'"
    )
    await finish(session_factory, "delivery-0001", "dead", "attempts_exhausted")

    outcome = await record(session_factory, raw_body=raw, received_at=later(hours=30))

    assert outcome is IntakeOutcome.REQUEUED
    row = await delivery(session_factory)
    assert (row.status, row.result, row.attempts) == ("queued", None, 0)
    assert bytes(row.payload) == raw
    assert row.requeue_count == 1
    # Due now and good for another 24 hours ...
    assert row.next_attempt_at == later(hours=30)
    assert row.expires_at == later(hours=54)
    assert row.finished_at is None
    # ... but its place in time is still its FIRST arrival, so a handler
    # cannot mistake it for a new event.
    assert row.received_at == T0
    # What went wrong last time stays readable.
    assert row.error_type == "ValueError"


async def test_dead_delivery_is_not_restarted_by_a_different_body(
    session_factory: SessionFactory,
) -> None:
    await record(session_factory)
    await finish(session_factory, "delivery-0001", "dead", "expired")

    outcome = await record(session_factory, raw_body=body(action="closed"))

    assert outcome is IntakeOutcome.CONFLICT
    row = await delivery(session_factory)
    assert (row.status, row.payload, row.requeue_count) == ("dead", None, 0)


# --- Intake: two requests at the same moment ---------------------------------


async def test_simultaneous_arrivals_of_one_id_create_exactly_one_delivery(
    committing_sessions: SessionFactory,
) -> None:
    # Real connections, really at the same time. The unique index decides.
    outcomes = await asyncio.gather(*(record(committing_sessions) for _ in range(8)))

    assert sorted(outcomes) == [IntakeOutcome.DUPLICATE] * 7 + [IntakeOutcome.NEW]
    assert len(await all_deliveries(committing_sessions)) == 1


async def test_simultaneous_arrivals_with_different_bodies_keep_the_first_only(
    committing_sessions: SessionFactory,
) -> None:
    outcomes = await asyncio.gather(
        *(record(committing_sessions, raw_body=body(n=n)) for n in range(6))
    )

    assert sorted(outcomes) == [IntakeOutcome.CONFLICT] * 5 + [IntakeOutcome.NEW]
    (row,) = await all_deliveries(committing_sessions)
    assert row.conflict_count == 5
    # The stored payload matches the stored fingerprint: no mix of two.
    assert payload_fingerprint(bytes(row.payload)) == row.payload_sha256


# --- The rules -------------------------------------------------------------------


def test_retry_rules_fit_together() -> None:
    assert MAX_ATTEMPTS == 5
    assert len(RETRY_WAITS) == MAX_ATTEMPTS - 1
    assert list(RETRY_WAITS) == sorted(RETRY_WAITS)
    assert [wait_after_attempt(n) for n in range(1, MAX_ATTEMPTS)] == list(RETRY_WAITS)
    assert wait_after_attempt(MAX_ATTEMPTS) == FINAL_ATTEMPT_GRACE
    # The last attempt must be over before the delivery is given up.
    assert timedelta(seconds=JOB_TIMEOUT_SECONDS) < FINAL_ATTEMPT_GRACE
    # Every attempt fits into the time a payload may be kept.
    assert sum(RETRY_WAITS, FINAL_ATTEMPT_GRACE) < QUEUE_TTL
    assert timedelta(hours=24) == QUEUE_TTL
    # GitHub redelivers for 3 days; duplicates are recognised far longer.
    assert timedelta(days=3) < RETENTION


# --- Queries of the worker ------------------------------------------------------


async def _due(
    sessions: SessionFactory, at: Any, delivery_id: str = "delivery-0001"
) -> Any:
    async with sessions() as session:
        return await store.lock_due_delivery(
            session, TEST, delivery_id, now=at, max_attempts=MAX_ATTEMPTS
        )


async def test_waiting_delivery_can_be_started_when_it_is_due(
    session_factory: SessionFactory,
) -> None:
    await record(session_factory)

    row = await _due(session_factory, T0)

    assert row is not None
    assert row.delivery_id == "delivery-0001"
    # The payload is not fetched by this query.
    assert "payload" in sqlalchemy.inspect(row).unloaded


@pytest.mark.parametrize(
    ("assignments", "reason"),
    [
        ("next_attempt_at = :t", "not due yet"),
        ("attempts = 5", "out of attempts"),
        ("expires_at = :t0", "expired"),
        (
            "status = 'processed', payload = NULL, next_attempt_at = NULL, "
            "finished_at = :t0",
            "processed",
        ),
        (
            "status = 'dead', payload = NULL, next_attempt_at = NULL, "
            "finished_at = :t0",
            "dead",
        ),
    ],
)
async def test_delivery_that_must_not_be_started_is_not_handed_out(
    session_factory: SessionFactory, assignments: str, reason: str
) -> None:
    await record(session_factory)
    values = {"t": later(seconds=1)} if ":t" in assignments.replace(":t0", "") else {}
    if ":t0" in assignments:
        values["t0"] = T0
    await change(session_factory, "delivery-0001", assignments, **values)

    assert await _due(session_factory, T0) is None, reason


async def test_unknown_delivery_id_cannot_be_started(
    session_factory: SessionFactory,
) -> None:
    assert await _due(session_factory, T0, "never-recorded") is None


async def test_delivery_locked_by_one_transaction_is_skipped_by_the_next(
    committing_sessions: SessionFactory,
) -> None:
    await record(committing_sessions)

    async with committing_sessions() as first, first.begin():
        held = await store.lock_due_delivery(
            first, TEST, "delivery-0001", now=T0, max_attempts=MAX_ATTEMPTS
        )
        assert held is not None
        # A second connection does not wait behind the lock; it gets nothing.
        assert await _due(committing_sessions, T0) is None

    assert await _due(committing_sessions, T0) is not None


async def test_attempt_lock_is_bound_to_the_attempt_number(
    session_factory: SessionFactory,
) -> None:
    raw = body()
    await record(session_factory, raw_body=raw)
    await change(session_factory, "delivery-0001", "attempts = 2")
    row_id = (await delivery(session_factory)).id

    async with session_factory() as session:
        # The attempt that is current gets the row, with the payload.
        current = await store.lock_attempt(session, TEST, row_id, 2)
        assert current is not None
        assert current.payload == raw
        # An attempt that was overtaken gets nothing.
        assert await store.lock_attempt(session, TEST, row_id, 1) is None
        assert await store.lock_attempt(session, TEST, row_id, 3) is None


async def test_attempt_lock_refuses_a_finished_delivery(
    session_factory: SessionFactory,
) -> None:
    await record(session_factory)
    await change(session_factory, "delivery-0001", "attempts = 1")
    await finish(session_factory, "delivery-0001")
    row_id = (await delivery(session_factory)).id

    async with session_factory() as session:
        assert await store.lock_attempt(session, TEST, row_id, 1) is None


async def _overdue(sessions: SessionFactory, at: Any) -> list[str]:
    async with sessions() as session:
        rows = await store.lock_overdue_deliveries(
            session, TEST, now=at, max_attempts=MAX_ATTEMPTS, limit=10
        )
        return [row.delivery_id for row in rows]


async def test_overdue_means_expired_or_out_of_attempts_and_past_its_due_time(
    session_factory: SessionFactory,
) -> None:
    for name in ("fresh", "expired", "exhausted", "last-attempt-running", "done"):
        await record(session_factory, name)
    await change(session_factory, "expired", "expires_at = :t", t=later(minutes=5))
    await change(session_factory, "exhausted", "attempts = 5")
    # Out of attempts, but its last attempt may still be running.
    await change(
        session_factory,
        "last-attempt-running",
        "attempts = 5, next_attempt_at = :t",
        t=later(minutes=7),
    )
    await change(session_factory, "done", "expires_at = :t", t=later(minutes=5))
    await finish(session_factory, "done")

    assert await _overdue(session_factory, later(minutes=5)) == ["expired", "exhausted"]
    assert await _overdue(session_factory, later(minutes=7)) == [
        "expired",
        "exhausted",
        "last-attempt-running",
    ]


async def test_overdue_query_skips_a_delivery_that_is_being_worked_on(
    committing_sessions: SessionFactory,
) -> None:
    await record(committing_sessions)
    row_id = (await delivery(committing_sessions)).id
    await change(committing_sessions, "delivery-0001", "attempts = 5")

    async with committing_sessions() as worker, worker.begin():
        assert await store.lock_attempt(worker, TEST, row_id, 5) is not None
        # The sweep must not wait behind a running attempt, and must not
        # give the delivery up under its hands.
        assert await _overdue(committing_sessions, later(hours=1)) == []

    assert await _overdue(committing_sessions, later(hours=1)) == ["delivery-0001"]


async def test_due_ids_are_the_startable_deliveries_longest_waiting_first(
    session_factory: SessionFactory,
) -> None:
    for name in ("b", "a", "later", "exhausted", "expired", "done"):
        await record(session_factory, name)
    await change(session_factory, "b", "next_attempt_at = :t", t=later(seconds=-20))
    await change(session_factory, "a", "next_attempt_at = :t", t=later(seconds=-40))
    await change(session_factory, "later", "next_attempt_at = :t", t=later(minutes=5))
    await change(session_factory, "exhausted", "attempts = 5")
    await change(session_factory, "expired", "expires_at = :t", t=T0)
    await finish(session_factory, "done")

    async with session_factory() as session:
        ids = await store.due_delivery_ids(
            session, TEST, now=T0, max_attempts=MAX_ATTEMPTS, limit=10
        )
        first = await store.due_delivery_ids(
            session, TEST, now=T0, max_attempts=MAX_ATTEMPTS, limit=1
        )

    assert ids == ["a", "b"]
    assert first == ["a"]


async def test_purge_deletes_old_finished_rows_only(
    session_factory: SessionFactory,
) -> None:
    for name in ("old-done", "old-dead", "old-waiting"):
        await record(session_factory, name, received_at=later(days=-31))
    await record(session_factory, "new-done")
    await finish(session_factory, "old-done")
    await finish(session_factory, "old-dead", "dead", "expired")
    await finish(session_factory, "new-done")

    async with session_factory() as session, session.begin():
        purged = await store.purge_finished_deliveries(
            session, TEST, received_before=later(days=-30)
        )

    assert purged == 2
    left = {row.delivery_id for row in await all_deliveries(session_factory)}
    # A waiting row is never purged: the sweep gives it up first.
    assert left == {"old-waiting", "new-done"}


async def test_reading_a_delivery_does_not_fetch_its_payload(
    session_factory: SessionFactory,
) -> None:
    await record(session_factory)

    async with session_factory() as session:
        row = await store.get_delivery(session, TEST, "delivery-0001")
        missing = await store.get_delivery(session, TEST, "never-recorded")

    assert row is not None
    assert "payload" in sqlalchemy.inspect(row).unloaded
    assert missing is None


# --- The report -----------------------------------------------------------------


async def test_overview_counts_without_reading_a_payload(
    session_factory: SessionFactory,
) -> None:
    for number in range(5):
        await record(
            session_factory, f"delivery-{number}", received_at=later(minutes=number)
        )
    await finish(session_factory, "delivery-0")
    await finish(session_factory, "delivery-1", "dead", "expired")
    await change(session_factory, "delivery-2", "expires_at = :t", t=later(hours=1))

    overview = await DeliveryReports(
        session_factory, clock=MovableClock(later(hours=2))
    ).overview(latest=3)

    assert overview.by_status == {"queued": 3, "processed": 1, "dead": 1}
    assert overview.payloads_held == 3
    assert overview.overdue == 1
    assert overview.oldest_queued_at == later(minutes=2)
    assert [row.delivery_id for row in overview.latest] == [
        "delivery-4",
        "delivery-3",
        "delivery-2",
    ]
    for row in overview.latest:
        assert "payload" in sqlalchemy.inspect(row).unloaded


async def test_overview_of_an_empty_table(session_factory: SessionFactory) -> None:
    overview = await DeliveryReports(session_factory).overview()

    assert overview.by_status == {}
    assert (overview.payloads_held, overview.overdue) == (0, 0)
    assert overview.oldest_queued_at is None
    assert overview.latest == ()


# --- Cleanup of the synthetic check ---------------------------------------------


async def test_cleanup_deletes_the_rows_of_one_installation_only(
    session_factory: SessionFactory,
) -> None:
    await record(session_factory, "synthetic-1", installation_id=9001)
    await record(session_factory, "synthetic-2", installation_id=9001)
    await record(session_factory, "real", installation_id=4242)
    await record(session_factory, "no-installation", installation_id=None)

    async with session_factory() as session, session.begin():
        deleted = await store.delete_installation_deliveries(
            session, TEST, github_installation_id=9001
        )

    assert deleted == 2
    left = {row.delivery_id for row in await all_deliveries(session_factory)}
    assert left == {"real", "no-installation"}


async def test_cleanup_by_id_list_cannot_reach_another_installation(
    session_factory: SessionFactory,
) -> None:
    await record(session_factory, "synthetic-1", installation_id=9001)
    await record(session_factory, "synthetic-2", installation_id=9001)
    await record(session_factory, "real", installation_id=4242)

    async with session_factory() as session, session.begin():
        deleted = await store.delete_installation_deliveries(
            session,
            TEST,
            github_installation_id=9001,
            # "real" is in the list, but names another installation.
            delivery_ids=["synthetic-1", "real"],
        )

    assert deleted == 1
    left = {row.delivery_id for row in await all_deliveries(session_factory)}
    assert left == {"synthetic-2", "real"}


# --- Every query says on whose behalf it runs -----------------------------------


async def test_every_function_refuses_a_caller_without_a_context(
    session_factory: SessionFactory,
) -> None:
    functions = [
        function
        for name, function in inspect.getmembers(store, inspect.iscoroutinefunction)
        if not name.startswith("_") and function.__module__ == store.__name__
    ]
    assert len(functions) >= 9

    async with session_factory() as session:
        for function in functions:
            parameters = inspect.signature(function).parameters
            assert list(parameters)[:2] == ["session", "ctx"], function.__name__
            # Placeholders for whatever else the function requires: the
            # refusal comes before any of it is looked at.
            others = {
                name: None
                for name, parameter in list(parameters.items())[2:]
                if parameter.default is inspect.Parameter.empty
            }
            with pytest.raises(TypeError, match="SystemContext"):
                await function(session, None, **others)


# --- Rules the database enforces by itself ---------------------------------------


@pytest.mark.parametrize(
    ("assignments", "constraint"),
    [
        # Finished, but the payload is still there.
        (
            "status = 'processed', next_attempt_at = NULL, finished_at = now()",
            "payload_only_while_queued",
        ),
        (
            "status = 'dead', next_attempt_at = NULL, finished_at = now()",
            "payload_only_while_queued",
        ),
        # Waiting without a payload could never be processed.
        ("payload = NULL", "payload_only_while_queued"),
        # Waiting without a due time would wait forever.
        ("next_attempt_at = NULL", "due_time_only_while_queued"),
        ("finished_at = now()", "finished_unless_queued"),
        (
            "status = 'archived', payload = NULL, next_attempt_at = NULL, "
            "finished_at = now()",
            "status_known",
        ),
        ("attempts = -1", "attempts_not_negative"),
    ],
)
async def test_database_refuses_a_row_that_breaks_a_rule(
    session_factory: SessionFactory, assignments: str, constraint: str
) -> None:
    await record(session_factory)

    with pytest.raises(IntegrityError, match=constraint):
        await change(session_factory, "delivery-0001", assignments)


async def test_database_refuses_a_fingerprint_of_another_length(
    session_factory: SessionFactory,
) -> None:
    # An INSERT: once stored, a fingerprint cannot be changed at all.
    async with session_factory() as session:
        with pytest.raises(IntegrityError, match="payload_sha256_length"):
            await session.execute(
                text(
                    "INSERT INTO webhook_deliveries (delivery_id, event, status, "
                    "payload, payload_sha256, body_bytes, received_at, expires_at, "
                    "next_attempt_at) VALUES ('delivery-0001', 'push', 'queued', "
                    "'x', 'abc', 1, now(), now(), now())"
                )
            )


async def test_database_refuses_a_second_row_for_the_same_delivery_id(
    session_factory: SessionFactory,
) -> None:
    await record(session_factory)

    async with session_factory() as session:
        with pytest.raises(IntegrityError, match="uq_webhook_deliveries_delivery_id"):
            await session.execute(
                text(
                    "INSERT INTO webhook_deliveries (delivery_id, event, status, "
                    "payload, payload_sha256, body_bytes, received_at, expires_at, "
                    "next_attempt_at) SELECT delivery_id, event, status, payload, "
                    "payload_sha256, body_bytes, received_at, expires_at, "
                    "next_attempt_at FROM webhook_deliveries"
                )
            )


async def test_error_messages_of_the_database_do_not_quote_the_payload(
    session_factory: SessionFactory,
) -> None:
    await record(session_factory)

    with pytest.raises(IntegrityError) as caught:
        await change(
            session_factory,
            "delivery-0001",
            "payload = :p, status = 'processed', next_attempt_at = NULL, "
            "finished_at = now()",
            p=LEAK_MARKER.encode(),
        )

    # The engine hides parameter values (core/database.py).
    assert LEAK_MARKER not in str(caught.value)


def test_rules_module_names_its_results() -> None:
    assert rules.RESULT_ATTEMPTS_EXHAUSTED == "attempts_exhausted"
    assert rules.RESULT_EXPIRED == "expired"
