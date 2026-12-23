"""The receiving service with in-memory fakes: order of the steps, every
outcome, and what happens when recording or queueing fails. No database and
no Redis here; the real intake is tested in test_webhook_deliveries.py."""

import io
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr

from app.core.errors import (
    BadRequestError,
    ConflictError,
    ServiceUnavailableError,
    UnauthorizedError,
)
from app.core.logging import configure_logging
from app.github.webhook_signature import SIGNATURE_HEADER
from app.services import webhooks
from app.services.webhooks import WebhookReceipt, WebhookService
from support.webhooks import (
    DELIVERY_ID,
    PAYLOAD_MARKER,
    WEBHOOK_SECRET,
    FakeIntake,
    FakeJobQueue,
    SteppingClock,
    payload_bytes,
    signed_headers,
)

START = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def store() -> FakeIntake:
    return FakeIntake()


@pytest.fixture
def queue() -> FakeJobQueue:
    return FakeJobQueue()


@pytest.fixture
def service(store: FakeIntake, queue: FakeJobQueue) -> WebhookService:
    return WebhookService(
        secret=SecretStr(WEBHOOK_SECRET),
        intake=store,  # type: ignore[arg-type]
        queue=queue,  # type: ignore[arg-type]
        clock=SteppingClock(START),
    )


async def _receive(
    service: WebhookService,
    body: bytes,
    event: str | None = "pull_request",
    delivery_id: str | None = DELIVERY_ID,
    signature: str | None = "valid",
) -> WebhookReceipt:
    if signature == "valid":
        signature = signed_headers(body)[SIGNATURE_HEADER]
    return await service.receive(
        raw_body=body, signature=signature, delivery_id=delivery_id, event=event
    )


# --- Accepted ----------------------------------------------------------------


async def test_valid_delivery_is_recorded_and_then_queued(
    service: WebhookService, store: FakeIntake, queue: FakeJobQueue
) -> None:
    body = payload_bytes()

    receipt = await _receive(service, body)

    assert receipt == WebhookReceipt(status="accepted", delivery_id=DELIVERY_ID)
    row = store.rows[DELIVERY_ID]
    assert row["event"] == "pull_request"
    assert row["received_at"] == START + timedelta(seconds=1)
    # The job is a pointer: the delivery id and nothing else.
    assert queue.jobs == [DELIVERY_ID]


async def test_the_recorded_payload_is_the_exact_verified_body(
    service: WebhookService, store: FakeIntake
) -> None:
    body = b'{ "action" :  "opened" ,"x":"\\u00e9"}'

    await _receive(service, body)

    assert store.rows[DELIVERY_ID]["payload"] == body


async def test_nothing_is_queued_before_the_delivery_is_recorded(
    service: WebhookService, store: FakeIntake, queue: FakeJobQueue
) -> None:
    seen: list[int] = []
    enqueue = queue.enqueue_webhook

    async def watching(delivery_id: str) -> bool:
        # When the job is queued, the row must exist already. A worker that
        # is faster than the API would otherwise find nothing.
        seen.append(len(store.rows))
        return await enqueue(delivery_id)

    queue.enqueue_webhook = watching  # type: ignore[method-assign]

    await _receive(service, payload_bytes())

    assert seen == [1]


# --- Signature first ---------------------------------------------------------


@pytest.mark.parametrize("signature", [None, "", "sha256=" + "0" * 64, "sha1=abc"])
async def test_bad_signature_is_refused_and_nothing_happens(
    service: WebhookService,
    store: FakeIntake,
    queue: FakeJobQueue,
    signature: str | None,
) -> None:
    with pytest.raises(UnauthorizedError, match="Invalid webhook signature"):
        await _receive(service, payload_bytes(), signature=signature)

    assert store.calls == 0
    assert queue.jobs == []


async def test_body_is_not_parsed_before_the_signature_is_verified(
    service: WebhookService, monkeypatch: pytest.MonkeyPatch
) -> None:
    def must_not_parse(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("the body was parsed before its signature was checked")

    monkeypatch.setattr(webhooks, "_parse_object", must_not_parse)

    with pytest.raises(UnauthorizedError):
        await _receive(service, payload_bytes(), signature="sha256=" + "0" * 64)


async def test_wrong_signature_wins_over_every_other_problem(
    service: WebhookService,
) -> None:
    # Invalid JSON, no event, no delivery id AND a bad signature: the answer
    # is about the signature only, so nothing about the rest is revealed.
    with pytest.raises(UnauthorizedError):
        await _receive(
            service, b"{not json", event=None, delivery_id=None, signature="sha256=x"
        )


async def test_signature_of_another_secret_is_refused(
    service: WebhookService,
) -> None:
    body = payload_bytes()
    forged = signed_headers(body, secret="another-secret-" + "0" * 32)

    with pytest.raises(UnauthorizedError):
        await _receive(service, body, signature=forged[SIGNATURE_HEADER])


async def test_body_changed_after_signing_is_refused(
    service: WebhookService,
) -> None:
    signature = signed_headers(payload_bytes())[SIGNATURE_HEADER]

    with pytest.raises(UnauthorizedError):
        await _receive(service, payload_bytes(action="closed"), signature=signature)


# --- Headers and body --------------------------------------------------------


@pytest.mark.parametrize(
    ("event", "delivery_id"),
    [
        (None, DELIVERY_ID),
        ("pull_request", None),
        ("Pull Request", DELIVERY_ID),
        ("pull_request", "bad id with spaces"),
    ],
)
async def test_signed_request_with_bad_headers_is_a_400(
    service: WebhookService,
    store: FakeIntake,
    event: str | None,
    delivery_id: str | None,
) -> None:
    with pytest.raises(BadRequestError, match="delivery headers"):
        await _receive(service, payload_bytes(), event=event, delivery_id=delivery_id)

    assert store.calls == 0


@pytest.mark.parametrize(
    "body",
    [b"", b"{not json", b"[1, 2]", b'"text"', b"null", b"\xff\xfe", b"[" * 5000],
)
async def test_signed_body_that_is_not_a_json_object_is_a_400(
    service: WebhookService, store: FakeIntake, body: bytes
) -> None:
    with pytest.raises(BadRequestError, match="JSON object"):
        await _receive(service, body)

    assert store.calls == 0


# --- Events that are not queued ----------------------------------------------


async def test_ping_is_answered_and_not_queued(
    service: WebhookService, store: FakeIntake, queue: FakeJobQueue
) -> None:
    receipt = await _receive(service, b'{"zen": "Keep it simple."}', event="ping")

    assert receipt.status == "pong"
    assert store.calls == 0
    assert queue.jobs == []


@pytest.mark.parametrize("event", ["star", "push", "issues", "workflow_run"])
async def test_unhandled_events_are_ignored_without_parsing_or_storing(
    service: WebhookService,
    store: FakeIntake,
    queue: FakeJobQueue,
    monkeypatch: pytest.MonkeyPatch,
    event: str,
) -> None:
    monkeypatch.setattr(
        webhooks, "_parse_object", lambda body: pytest.fail("must not be parsed")
    )

    receipt = await _receive(service, payload_bytes(), event=event)

    assert receipt.status == "ignored"
    assert store.calls == 0
    assert queue.jobs == []


# --- Duplicates and conflicts -------------------------------------------------


async def test_second_delivery_with_the_same_id_is_a_duplicate(
    service: WebhookService, store: FakeIntake, queue: FakeJobQueue
) -> None:
    body = payload_bytes()

    first = await _receive(service, body)
    second = await _receive(service, body)

    assert (first.status, second.status) == ("accepted", "duplicate")
    # The duplicate queued nothing.
    assert queue.jobs == [DELIVERY_ID]


async def test_other_delivery_ids_are_not_duplicates(
    service: WebhookService, queue: FakeJobQueue
) -> None:
    body = payload_bytes()

    await _receive(service, body, delivery_id="first-delivery-0001")
    receipt = await _receive(service, body, delivery_id="second-delivery-0002")

    assert receipt.status == "accepted"
    assert len(queue.jobs) == 2


async def test_same_id_with_another_body_is_a_conflict_and_queues_nothing(
    service: WebhookService, store: FakeIntake, queue: FakeJobQueue
) -> None:
    original = payload_bytes()
    await _receive(service, original)

    with pytest.raises(ConflictError, match="different payload"):
        await _receive(service, payload_bytes(action="closed"))

    # The stored delivery is untouched, and no second job exists.
    assert store.rows[DELIVERY_ID]["payload"] == original
    assert store.rows[DELIVERY_ID]["conflicts"] == 1
    assert queue.jobs == [DELIVERY_ID]


async def test_same_id_and_body_under_another_event_name_is_a_conflict(
    service: WebhookService, queue: FakeJobQueue
) -> None:
    # The event name travels in a header GitHub does not sign.
    body = payload_bytes()
    await _receive(service, body, event="pull_request")

    with pytest.raises(ConflictError):
        await _receive(service, body, event="installation")

    assert queue.jobs == [DELIVERY_ID]


async def test_redelivery_of_a_delivery_that_was_given_up_is_accepted_again(
    service: WebhookService, store: FakeIntake, queue: FakeJobQueue
) -> None:
    body = payload_bytes()
    await _receive(service, body)
    store.rows[DELIVERY_ID]["status"] = "dead"

    receipt = await _receive(service, body)

    assert receipt.status == "accepted"
    assert queue.jobs == [DELIVERY_ID, DELIVERY_ID]
    # The time of the first arrival is kept.
    assert store.rows[DELIVERY_ID]["received_at"] == START + timedelta(seconds=1)


# --- When recording or queueing fails ----------------------------------------


async def test_delivery_that_cannot_be_recorded_is_a_503_and_nothing_is_queued(
    service: WebhookService, store: FakeIntake, queue: FakeJobQueue
) -> None:
    store.fail = True

    # Not a 2XX: GitHub marks the delivery as failed and it can be
    # redelivered. Answering 202 here would lose the event silently.
    with pytest.raises(ServiceUnavailableError, match="could not be recorded"):
        await _receive(service, payload_bytes())

    assert queue.jobs == []

    store.fail = False
    assert (await _receive(service, payload_bytes())).status == "accepted"


async def test_failed_enqueue_still_answers_accepted(
    service: WebhookService, store: FakeIntake, queue: FakeJobQueue
) -> None:
    queue.fail = True

    # The delivery is in the database; the worker's sweep will queue it.
    receipt = await _receive(service, payload_bytes())

    assert receipt.status == "accepted"
    assert DELIVERY_ID in store.rows


async def test_job_that_is_already_waiting_changes_nothing_about_the_answer(
    service: WebhookService, queue: FakeJobQueue
) -> None:
    queue.already_queued = True

    assert (await _receive(service, payload_bytes())).status == "accepted"


async def test_errors_do_not_chain_the_original_exception(
    service: WebhookService, store: FakeIntake
) -> None:
    store.fail = True

    with pytest.raises(ServiceUnavailableError) as caught:
        await _receive(service, payload_bytes())

    assert caught.value.__context__ is None


# --- Logs --------------------------------------------------------------------


async def test_logs_contain_ids_and_sizes_but_no_payload_and_no_secret(
    service: WebhookService, store: FakeIntake, queue: FakeJobQueue
) -> None:
    buffer = io.StringIO()
    configure_logging("DEBUG", "json", stream=buffer)
    body = payload_bytes()
    signature = signed_headers(body)[SIGNATURE_HEADER]

    await _receive(service, body)
    await _receive(service, body)
    await _receive(service, body, event="star")
    await _receive(service, body, event="ping")
    with pytest.raises(UnauthorizedError):
        await _receive(service, body, signature="sha256=" + "f" * 64)
    with pytest.raises(BadRequestError):
        await _receive(service, body, delivery_id=None)
    with pytest.raises(BadRequestError):
        await _receive(service, PAYLOAD_MARKER.encode(), delivery_id="other-id-1")
    with pytest.raises(ConflictError):
        await _receive(service, payload_bytes(action="closed"))
    queue.fail = True
    await _receive(service, body, delivery_id="other-id-2")
    store.fail = True
    with pytest.raises(ServiceUnavailableError):
        await _receive(service, body, delivery_id="other-id-3")

    logged = buffer.getvalue()
    lines = [json.loads(line) for line in logged.splitlines()]
    events = [line["event"] for line in lines]
    assert events == [
        "webhook_accepted",
        "webhook_duplicate",
        "webhook_ignored",
        "webhook_ping",
        "webhook_signature_invalid",
        "webhook_headers_invalid",
        "webhook_body_invalid",
        "webhook_delivery_conflict",
        "webhook_enqueue_deferred",
        "webhook_accepted",
        "webhook_record_failed",
    ]
    accepted = lines[0]
    assert accepted["delivery_id"] == DELIVERY_ID
    assert accepted["installation_id"] == 4242
    assert accepted["repository_id"] == 777
    assert accepted["body_bytes"] == len(body)
    # Nothing from the body, not the signature, not the secret.
    assert PAYLOAD_MARKER not in logged
    assert signature not in logged
    assert signature.removeprefix("sha256=") not in logged
    assert "f" * 64 not in logged
    assert WEBHOOK_SECRET not in logged
