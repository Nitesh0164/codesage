"""Helpers for delivery tests: recording, reading rows, a movable clock."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.github.webhook_events import WebhookEnvelope
from app.jobs.worker import build_worker
from app.services.webhook_deliveries import DeliveryIntake, IntakeOutcome

SessionFactory = async_sessionmaker[AsyncSession]

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

# A string that exists only inside test payloads. If it ever shows up in a
# log line, in Redis or in an error column, payload content leaked.
LEAK_MARKER = "PRIVATE-REPO-DATA-MUST-NOT-LEAK-c41e"


class MovableClock:
    """A clock that stands still until a test moves it."""

    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, by: timedelta) -> datetime:
        self.now += by
        return self.now


def body(**fields: Any) -> bytes:
    """A small JSON payload that carries the leak marker."""
    return json.dumps({"action": "opened", "note": LEAK_MARKER, **fields}).encode()


def envelope(
    delivery_id: str = "delivery-0001",
    *,
    event: str = "pull_request",
    action: str | None = "opened",
    installation_id: int | None = 4242,
    repository_id: int | None = 777,
    received_at: datetime = T0,
) -> WebhookEnvelope:
    return WebhookEnvelope(
        delivery_id=delivery_id,
        event=event,
        action=action,
        installation_id=installation_id,
        repository_id=repository_id,
        received_at=received_at,
    )


async def record(
    sessions: SessionFactory,
    delivery_id: str = "delivery-0001",
    raw_body: bytes | None = None,
    **fields: Any,
) -> IntakeOutcome:
    """Record one arrival the way the API does."""
    return await DeliveryIntake(sessions, text_version="v1").record(
        envelope(delivery_id, **fields), body() if raw_body is None else raw_body
    )


async def delivery(sessions: SessionFactory, delivery_id: str = "delivery-0001") -> Any:
    """Every column of one delivery row (payload included), or None."""
    async with sessions() as session:
        return (
            await session.execute(
                text("SELECT * FROM webhook_deliveries WHERE delivery_id = :id"),
                {"id": delivery_id},
            )
        ).one_or_none()


async def all_deliveries(sessions: SessionFactory) -> list[Any]:
    async with sessions() as session:
        rows = await session.execute(
            text("SELECT * FROM webhook_deliveries ORDER BY id")
        )
        return list(rows)


async def change(
    sessions: SessionFactory, delivery_id: str, assignments: str, **values: Any
) -> None:
    """Edit a row directly, to put it into a state a test needs.

    ``assignments`` is SQL written in the test, never input.
    """
    async with sessions() as session, session.begin():
        await session.execute(
            text(
                f"UPDATE webhook_deliveries SET {assignments} "  # noqa: S608
                "WHERE delivery_id = :delivery_id"
            ),
            {"delivery_id": delivery_id, **values},
        )


async def finish(
    sessions: SessionFactory,
    delivery_id: str,
    status: str = "processed",
    result: str = "applied",
    at: datetime = T0,
) -> None:
    """Put a row into a finished state, as the worker would leave it."""
    await change(
        sessions,
        delivery_id,
        "status = :status, result = :result, payload = NULL, "
        "next_attempt_at = NULL, finished_at = :at",
        status=status,
        result=result,
        at=at,
    )


async def run_worker(settings: Settings) -> None:
    """Start a worker, let it run its sweep and every queued job, stop it."""
    worker = build_worker(settings, burst=True)
    # A burst worker looks at the queue, waits one poll interval and looks
    # again before it stops. Half a second per run adds up over the tests.
    worker.poll_delay_s = 0.02
    try:
        await worker.async_run()
    finally:
        await worker.close()
