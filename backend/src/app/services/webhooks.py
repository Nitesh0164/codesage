"""Receives one GitHub webhook delivery: verify, record, queue.

The order matters and is fixed:

    1. signature over the raw body      -> 401 if wrong
    2. shape of the two id headers      -> 400
    3. event not handled                -> "ignored" / "pong", nothing stored
    4. parse the JSON body              -> 400
    5. record the delivery in PostgreSQL (one transaction)
         first arrival of this id       -> stored, continue with 6
         same id, same body             -> "duplicate" (or accepted again
                                           if the delivery had been given up)
         same id, different body        -> 409, nothing changes
         database not reachable         -> 503, GitHub may redeliver
    6. queue a job                      -> "accepted", whatever happens here

After step 5 the delivery is safe: it is in PostgreSQL. Step 6 only tells
the worker a little sooner. If the queue is down, the worker's sweep finds
the delivery within a minute, so the answer is still 202.

Nothing is parsed before step 1 succeeded, and nothing from the body is
ever logged: only ids, names, sizes and outcomes.
"""

import json
from typing import Any, Literal

import structlog
from pydantic import BaseModel, SecretStr

from app.core.clock import Clock, utc_now
from app.core.errors import (
    BadRequestError,
    ConflictError,
    ServiceUnavailableError,
    UnauthorizedError,
)
from app.github.webhook_events import (
    HANDLED_EVENTS,
    PING_EVENT,
    build_envelope,
    valid_delivery_id,
    valid_event_name,
)
from app.github.webhook_signature import verify_signature
from app.jobs.queue import JobQueue
from app.services.webhook_deliveries import DeliveryIntake, IntakeOutcome

log = structlog.get_logger(__name__)

ReceiptStatus = Literal["accepted", "duplicate", "ignored", "pong"]


class WebhookReceipt(BaseModel):
    status: ReceiptStatus
    delivery_id: str


class WebhookService:
    def __init__(
        self,
        secret: SecretStr,
        intake: DeliveryIntake,
        queue: JobQueue,
        clock: Clock = utc_now,
    ) -> None:
        self._secret = secret
        self._intake = intake
        self._queue = queue
        self._clock = clock

    async def receive(
        self,
        *,
        raw_body: bytes,
        signature: str | None,
        delivery_id: str | None,
        event: str | None,
    ) -> WebhookReceipt:
        # 1. Who sent this? Decided on the raw bytes, before anything else.
        secret = self._secret.get_secret_value().encode("utf-8")
        if not verify_signature(secret, raw_body, signature):
            log.warning(
                "webhook_signature_invalid",
                signature_present=signature is not None,
                body_bytes=len(raw_body),
            )
            # One message for "missing" and "wrong": no hints for a guesser.
            raise UnauthorizedError("Invalid webhook signature.")

        # 2. The id headers are not signed; they only need a sane shape.
        delivery = valid_delivery_id(delivery_id)
        event_name = valid_event_name(event)
        if delivery is None or event_name is None:
            log.warning("webhook_headers_invalid", body_bytes=len(raw_body))
            raise BadRequestError("Missing or malformed GitHub delivery headers.")

        # 3. Events nobody handles are acknowledged and forgotten.
        if event_name == PING_EVENT:
            log.info("webhook_ping", delivery_id=delivery)
            return WebhookReceipt(status="pong", delivery_id=delivery)
        if event_name not in HANDLED_EVENTS:
            log.info("webhook_ignored", delivery_id=delivery, github_event=event_name)
            return WebhookReceipt(status="ignored", delivery_id=delivery)

        # 4. Only now is the body parsed.
        payload = _parse_object(raw_body)
        if payload is None:
            log.warning("webhook_body_invalid", delivery_id=delivery)
            raise BadRequestError("The request body must be a JSON object.")
        envelope = build_envelope(delivery, event_name, payload, self._clock())
        fields = {
            "github_event": envelope.event,
            "action": envelope.action,
            "installation_id": envelope.installation_id,
            "repository_id": envelope.repository_id,
            "delivery_id": delivery,
            "body_bytes": len(raw_body),
        }

        # 5. Record it. The unique delivery id in PostgreSQL decides what
        #    this arrival is.
        problem: str | None = None
        outcome: IntakeOutcome | None = None
        try:
            outcome = await self._intake.record(envelope, raw_body)
        except Exception as exc:
            problem = type(exc).__name__
        if outcome is None:
            # Not stored, so not acknowledged: GitHub marks the delivery as
            # failed and it can be redelivered.
            log.error("webhook_record_failed", error_type=problem, **fields)
            raise ServiceUnavailableError(
                "The delivery could not be recorded. Redeliver it later."
            )
        if outcome is IntakeOutcome.CONFLICT:
            # GitHub never reuses a delivery id for other content. The
            # stored delivery is left alone.
            log.warning("webhook_delivery_conflict", **fields)
            raise ConflictError(
                "This delivery id was already used for a different payload."
            )
        if outcome is IntakeOutcome.DUPLICATE:
            log.info("webhook_duplicate", **fields)
            return WebhookReceipt(status="duplicate", delivery_id=delivery)

        # 6. Tell the worker. Best effort: the delivery is already safe.
        try:
            await self._queue.enqueue_webhook(delivery)
        except Exception as exc:
            log.warning(
                "webhook_enqueue_deferred", error_type=type(exc).__name__, **fields
            )
        log.info(
            "webhook_accepted", requeued=outcome is IntakeOutcome.REQUEUED, **fields
        )
        return WebhookReceipt(status="accepted", delivery_id=delivery)


def _parse_object(raw_body: bytes) -> dict[str, Any] | None:
    try:
        payload = json.loads(raw_body)
    except (ValueError, RecursionError):
        # ValueError covers invalid JSON and invalid UTF-8.
        return None
    return payload if isinstance(payload, dict) else None
