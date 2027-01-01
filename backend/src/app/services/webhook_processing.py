"""Processes recorded webhook deliveries, and recovers the ones left behind.

One attempt is two transactions:

    1. START   lock the delivery if it is due, count the attempt, and push
               its due time into the future. Committed at once, so the
               attempt is counted even if the worker dies right after.
    2. RUN     lock the delivery again, run the handler, mark it processed
               and drop the payload. ONE transaction: the handler's writes
               and the "processed" mark are committed together or not at all.

Why this is safe:

- Two jobs for the same delivery: only one can lock the row in step 1. The
  other finds nothing to start and counts no attempt.
- A worker that dies in step 2: the database rolls its transaction back.
  The delivery is still "queued" and becomes due again by itself.
- A handler that fails: step 2 is rolled back, the failure is noted, the
  next attempt starts after a wait. After the last attempt the delivery is
  "dead" and its payload is removed.

``recover`` is the safety net, run every minute by the worker: it gives up
deliveries that waited too long, deletes old rows and queues a job for
every delivery that is due. That also repairs a lost Redis queue.
"""

import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock, utc_now
from app.github.webhook_events import WebhookEnvelope
from app.models import DeliveryStatus, WebhookDelivery
from app.repositories.context import SystemContext
from app.repositories.webhook_deliveries import (
    due_delivery_ids,
    lock_attempt,
    lock_due_delivery,
    lock_overdue_deliveries,
    purge_finished_deliveries,
)
from app.services.installations import InstallationSyncService
from app.services.pull_requests import PullRequestIntake
from app.services.webhook_deliveries import (
    MAX_ATTEMPTS,
    RESULT_ATTEMPTS_EXHAUSTED,
    RESULT_EXPIRED,
    RETENTION,
    give_up,
    wait_after_attempt,
)

log = structlog.get_logger(__name__)

WORKER = SystemContext("webhook_worker")

# Rows handled by one sweep. More than that waits for the next minute.
SWEEP_LIMIT = 200

RESULT_NO_HANDLER = "no_handler"
RESULT_INVALID_PAYLOAD = "invalid_payload"

# A handler works inside the transaction it is given and never commits.
# It returns a short word for the status column, e.g. "applied".
DeliveryHandler = Callable[
    [AsyncSession, WebhookEnvelope, dict[str, Any]], Awaitable[str]
]
Enqueue = Callable[[str], Awaitable[bool]]


class ProcessOutcome(StrEnum):
    PROCESSED = "processed"
    # The attempt failed; another one follows after a wait.
    FAILED = "failed"
    # The last attempt failed; the delivery was given up.
    DEAD = "dead"
    # Nothing to start: finished, not due, taken by another job, or unknown.
    SKIPPED = "skipped"


@dataclass(frozen=True)
class RecoveryReport:
    given_up: int
    purged: int
    due: int
    queued: int


def build_handlers(
    sync: InstallationSyncService, pull_requests: PullRequestIntake
) -> dict[str, DeliveryHandler]:
    """event name -> handler, one for every event the API records."""
    return {
        "installation": sync.on_installation,
        "installation_repositories": sync.on_installation_repositories,
        "github_app_authorization": sync.on_authorization,
        "pull_request": pull_requests.on_pull_request,
        "repository": sync.on_repository,
    }


class WebhookProcessor:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        handlers: Mapping[str, DeliveryHandler],
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        self._handlers = handlers
        self._clock = clock

    async def process(self, delivery_id: str) -> ProcessOutcome:
        started = await self._start_attempt(delivery_id)
        if started is None:
            log.info("webhook_job_skipped", delivery_id=delivery_id)
            return ProcessOutcome.SKIPPED
        row_id, attempt = started

        failure: str | None = None
        fields: dict[str, Any] | None = None
        try:
            fields = await self._run_attempt(row_id, attempt)
        except Exception as exc:
            # Only the type: the message of an exception raised while
            # handling a payload may quote the payload.
            failure = type(exc).__name__
        # A worker that is shutting down cancels the job (CancelledError is
        # not an Exception). Nothing is noted then; the rollback leaves the
        # delivery queued and it becomes due again by itself.

        if failure is None:
            if fields is None:
                # A newer attempt took over between the two steps.
                log.info("webhook_job_skipped", delivery_id=delivery_id)
                return ProcessOutcome.SKIPPED
            log.info("webhook_job_finished", outcome="processed", **fields)
            return ProcessOutcome.PROCESSED

        dead = await self._note_failure(row_id, attempt, failure)
        log.error(
            "webhook_job_failed",
            delivery_id=delivery_id,
            attempt=attempt,
            error_type=failure,
            will_retry=not dead,
        )
        return ProcessOutcome.DEAD if dead else ProcessOutcome.FAILED

    async def _start_attempt(self, delivery_id: str) -> tuple[int, int] | None:
        """Step 1. Returns (row id, attempt number), or None."""
        now = self._clock()
        async with self._sessions() as session, session.begin():
            row = await lock_due_delivery(
                session, WORKER, delivery_id, now=now, max_attempts=MAX_ATTEMPTS
            )
            if row is None:
                return None
            row.attempts += 1
            row.last_attempt_at = now
            # From this commit on the delivery is "not due": a second job
            # for it finds nothing to start. If this attempt never reports
            # back, the delivery is due again at this time.
            row.next_attempt_at = now + wait_after_attempt(row.attempts)
            return row.id, row.attempts

    async def _run_attempt(self, row_id: int, attempt: int) -> dict[str, Any] | None:
        """Step 2. Returns the log fields, or None if the row is not ours."""
        async with self._sessions() as session, session.begin():
            row = await lock_attempt(session, WORKER, row_id, attempt)
            if row is None:
                return None
            envelope = _envelope(row)
            payload = _parse_object(row.payload)
            handler = self._handlers.get(row.event)
            if payload is None:
                # Cannot happen for a body the API accepted. Redelivering
                # the same bytes would not help, so it is not a failure.
                result = RESULT_INVALID_PAYLOAD
            elif handler is None:
                result = RESULT_NO_HANDLER
            else:
                result = str(await handler(session, envelope, payload))
            row.status = DeliveryStatus.PROCESSED.value
            row.result = result[:32]
            # The payload has done its job. Removed in the same commit.
            row.payload = None
            row.next_attempt_at = None
            row.finished_at = self._clock()
            fields = _log_fields(row)
        # Reached only after the commit.
        return fields

    async def _note_failure(self, row_id: int, attempt: int, error_type: str) -> bool:
        """Write down why the attempt failed. True if the delivery is dead."""
        async with self._sessions() as session, session.begin():
            row = await lock_attempt(session, WORKER, row_id, attempt)
            if row is None:
                return False
            row.error_type = error_type[:100]
            if attempt < MAX_ATTEMPTS:
                return False
            give_up(row, RESULT_ATTEMPTS_EXHAUSTED, self._clock())
            return True

    async def recover(self, enqueue: Enqueue) -> RecoveryReport:
        """Give up, clean up, and queue what is due. Safe to run any time."""
        now = self._clock()
        given_up: list[dict[str, Any]] = []
        async with self._sessions() as session, session.begin():
            overdue = await lock_overdue_deliveries(
                session, WORKER, now=now, max_attempts=MAX_ATTEMPTS, limit=SWEEP_LIMIT
            )
            for row in overdue:
                expired = row.expires_at <= now
                give_up(
                    row, RESULT_EXPIRED if expired else RESULT_ATTEMPTS_EXHAUSTED, now
                )
                given_up.append(_log_fields(row))
            purged = await purge_finished_deliveries(
                session, WORKER, received_before=now - RETENTION
            )
            due = await due_delivery_ids(
                session, WORKER, now=now, max_attempts=MAX_ATTEMPTS, limit=SWEEP_LIMIT
            )
        for fields in given_up:
            log.warning("webhook_delivery_given_up", **fields)

        queued = 0
        for delivery_id in due:
            try:
                # False: a job for this delivery is waiting already.
                queued += bool(await enqueue(delivery_id))
            except Exception as exc:
                # The queue is down. The rows stay due; the next sweep tries.
                log.warning(
                    "webhook_recovery_enqueue_failed", error_type=type(exc).__name__
                )
                break
        report = RecoveryReport(len(given_up), purged, len(due), queued)
        if given_up or purged or due:
            log.info(
                "webhook_recovery",
                given_up=report.given_up,
                purged=report.purged,
                due=report.due,
                queued=report.queued,
            )
        return report


def _envelope(row: WebhookDelivery) -> WebhookEnvelope:
    return WebhookEnvelope(
        delivery_id=row.delivery_id,
        event=row.event,
        action=row.action,
        installation_id=row.github_installation_id,
        repository_id=row.github_repository_id,
        received_at=row.received_at,
        authorized_consent_id=row.authorized_consent_id,
        authorized_switch_on_number=row.authorized_switch_on_number,
    )


def _log_fields(row: WebhookDelivery) -> dict[str, Any]:
    # Ids, names of events and counts. `event` is structlog's own name for
    # the log message, so the GitHub event is logged as `github_event`.
    fields: dict[str, Any] = {
        "delivery_id": row.delivery_id,
        "github_event": row.event,
        "action": row.action,
        "installation_id": row.github_installation_id,
        "repository_id": row.github_repository_id,
        "attempt": row.attempts,
        "result": row.result,
    }
    return {name: value for name, value in fields.items() if value is not None}


def _parse_object(raw: bytes | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None
