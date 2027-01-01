"""Helpers for webhook tests: signing, sample payloads and in-memory fakes."""

import json
from datetime import datetime, timedelta
from typing import Any

from app.github.webhook_events import (
    DELIVERY_HEADER,
    EVENT_HEADER,
    WebhookEnvelope,
)
from app.github.webhook_signature import SIGNATURE_HEADER, compute_signature
from app.services.webhook_deliveries import IntakeOutcome

# DUMMY, TEST-ONLY VALUE - not a secret.
# pragma: allowlist nextline secret
WEBHOOK_SECRET = "test-only-webhook-secret-00000000000003"

DELIVERY_ID = "72d3162e-cc78-11e3-81ab-4c9367dc0958"

# A string that exists only inside test payloads. If it ever shows up in a
# log line or in a queued job, payload content leaked.
PAYLOAD_MARKER = "PAYLOAD-CONTENT-MUST-NOT-LEAK-7f3a"


def payload_bytes(**overrides: Any) -> bytes:
    """A small synthetic `pull_request` payload."""
    payload: dict[str, Any] = {
        "action": "opened",
        "number": 5,
        "installation": {"id": 4242},
        "repository": {"id": 777, "full_name": PAYLOAD_MARKER},
        "pull_request": {"number": 5, "title": PAYLOAD_MARKER},
        **overrides,
    }
    return json.dumps(payload).encode("utf-8")


class SteppingClock:
    """A clock that moves one second forward every time it is read."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


def signed_headers(
    body: bytes,
    event: str = "pull_request",
    delivery_id: str = DELIVERY_ID,
    secret: str = WEBHOOK_SECRET,
) -> dict[str, str]:
    return {
        SIGNATURE_HEADER: compute_signature(secret.encode("utf-8"), body),
        EVENT_HEADER: event,
        DELIVERY_HEADER: delivery_id,
        "Content-Type": "application/json",
    }


class FakeIntake:
    """The rules of ``DeliveryIntake``, in memory, with a switch for failure."""

    def __init__(self) -> None:
        # delivery id -> what the first arrival stored
        self.rows: dict[str, dict[str, Any]] = {}
        self.fail = False
        self.calls = 0

    async def record(self, envelope: WebhookEnvelope, raw_body: bytes) -> IntakeOutcome:
        self.calls += 1
        if self.fail:
            raise ConnectionError("the database is down")
        row = self.rows.get(envelope.delivery_id)
        if row is None:
            self.rows[envelope.delivery_id] = {
                "event": envelope.event,
                "payload": raw_body,
                "received_at": envelope.received_at,
                "status": "queued",
                "conflicts": 0,
            }
            return IntakeOutcome.NEW
        if row["payload"] != raw_body or row["event"] != envelope.event:
            row["conflicts"] += 1
            return IntakeOutcome.CONFLICT
        if row["status"] == "dead":
            row["status"] = "queued"
            return IntakeOutcome.REQUEUED
        return IntakeOutcome.DUPLICATE


class FakeJobQueue:
    def __init__(self) -> None:
        self.jobs: list[str] = []
        self.review_runs: list[int] = []
        self.fail = False
        self.already_queued = False

    async def enqueue_review_run(self, run_id: int) -> bool:
        self.review_runs.append(run_id)
        return True

    async def enqueue_webhook(self, delivery_id: str) -> bool:
        if self.fail:
            raise ConnectionError("queue is down")
        if self.already_queued:
            return False
        self.jobs.append(delivery_id)
        return True
