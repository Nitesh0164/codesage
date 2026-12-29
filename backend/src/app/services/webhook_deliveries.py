"""Records an arriving webhook delivery in PostgreSQL, and the delivery rules.

The first arrival of a delivery id creates a row with the payload and the
status "queued". What a later arrival of the same id means is decided here,
inside one transaction that holds the row's lock:

    same body, still waiting or processed  -> a duplicate, nothing changes
    same body, given up ("dead")           -> accepted again, with new attempts
    another body or another event name     -> a conflict, refused and counted

With a pull request event the row also records what was authorized for its
repository at that moment: which consent, which switching on of the reviews.
Later arrivals never change that (see ``app.models.webhook_delivery``).

The body is compared through its SHA-256 fingerprint, which stays in the row
after the payload itself has been removed.
"""

import hashlib
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock, utc_now
from app.github.webhook_events import WebhookEnvelope
from app.models import DeliveryStatus, WebhookDelivery
from app.repositories.context import SystemContext
from app.repositories.webhook_deliveries import (
    DeliveryOverview,
    NewDelivery,
    delivery_overview,
    lock_or_create_delivery,
)

INTAKE = SystemContext("github_webhook_intake")
REPORT = SystemContext("delivery_report")

# The event for which "was this authorized when it arrived?" is recorded.
AUTHORIZED_EVENT = "pull_request"

# A delivery is started at most this often.
MAX_ATTEMPTS = 5
# How long after attempt 1, 2, 3, 4 started the next one may start.
RETRY_WAITS = (
    timedelta(seconds=30),
    timedelta(minutes=2),
    timedelta(minutes=10),
    timedelta(hours=1),
)
# The last attempt gets this long. A delivery still waiting after that is
# given up. Longer than a job may run (see JOB_TIMEOUT_SECONDS).
FINAL_ATTEMPT_GRACE = timedelta(minutes=2)
# A delivery nobody processed within this time is given up and its payload
# removed. This is the longest a payload can stay in the database.
QUEUE_TTL = timedelta(hours=24)
# Finished rows (no payload, ids and status only) are deleted after this.
# GitHub redelivers for 3 days, so duplicates are recognised far longer.
RETENTION = timedelta(days=30)

# Results of deliveries that were given up.
RESULT_ATTEMPTS_EXHAUSTED = "attempts_exhausted"
RESULT_EXPIRED = "expired"


class IntakeOutcome(StrEnum):
    NEW = "new"
    REQUEUED = "requeued"
    DUPLICATE = "duplicate"
    CONFLICT = "conflict"


def payload_fingerprint(raw_body: bytes) -> str:
    """SHA-256 of the request body, as 64 hex characters."""
    return hashlib.sha256(raw_body).hexdigest()


def wait_after_attempt(attempt: int) -> timedelta:
    """How long after attempt number ``attempt`` started the next may start."""
    if attempt < MAX_ATTEMPTS:
        return RETRY_WAITS[attempt - 1]
    return FINAL_ATTEMPT_GRACE


def give_up(row: WebhookDelivery, reason: str, now: datetime) -> None:
    """Mark a waiting delivery as dead. Its payload goes in the same step."""
    row.status = DeliveryStatus.DEAD.value
    row.result = reason
    row.payload = None
    row.next_attempt_at = None
    row.finished_at = now


class DeliveryIntake:
    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], *, text_version: str
    ) -> None:
        self._sessions = session_factory
        # The only version for which a consent counts.
        self._text_version = text_version

    async def record(self, envelope: WebhookEnvelope, raw_body: bytes) -> IntakeOutcome:
        """Store one verified arrival. Committed when this returns."""
        now = envelope.received_at
        new = NewDelivery(
            delivery_id=envelope.delivery_id,
            event=envelope.event,
            action=envelope.action,
            github_installation_id=envelope.installation_id,
            github_repository_id=envelope.repository_id,
            payload=raw_body,
            payload_sha256=payload_fingerprint(raw_body),
            received_at=now,
            expires_at=now + QUEUE_TTL,
            authorize_with=(
                self._text_version if envelope.event == AUTHORIZED_EVENT else None
            ),
        )
        # `session.begin()` commits when the block is left, also by `return`.
        async with self._sessions() as session, session.begin():
            row, created = await lock_or_create_delivery(session, INTAKE, new)
            if created:
                return IntakeOutcome.NEW
            if row.payload_sha256 != new.payload_sha256 or row.event != new.event:
                # Same id, different content. The stored delivery stays as
                # it is; the arrival is counted and refused.
                row.conflict_count += 1
                return IntakeOutcome.CONFLICT
            if row.status == DeliveryStatus.DEAD.value:
                # Redelivered after we gave up: a fresh start. The time of
                # first arrival stays, so the event keeps its place in time,
                # and so does what was authorized then.
                row.status = DeliveryStatus.QUEUED.value
                row.payload = raw_body
                row.result = None
                row.attempts = 0
                row.next_attempt_at = now
                row.expires_at = now + QUEUE_TTL
                row.finished_at = None
                row.requeue_count += 1
                return IntakeOutcome.REQUEUED
            return IntakeOutcome.DUPLICATE


class DeliveryReports:
    """Read-only numbers for ``uv run poe deliveries``."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        self._clock = clock

    async def overview(self, latest: int = 15) -> DeliveryOverview:
        async with self._sessions() as session:
            return await delivery_overview(
                session, REPORT, now=self._clock(), latest=latest
            )
