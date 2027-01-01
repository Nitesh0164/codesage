"""The signature check, and the shape rules for the unsigned headers."""

import hashlib
import hmac
from datetime import UTC, datetime

import pytest

from app.github.webhook_events import (
    HANDLED_EVENTS,
    WebhookEnvelope,
    build_envelope,
    valid_delivery_id,
    valid_event_name,
)
from app.github.webhook_signature import compute_signature, verify_signature
from support.webhooks import DELIVERY_ID

RECEIVED_AT = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

# DUMMY, TEST-ONLY VALUE - not a secret. This is the PUBLIC example from
# GitHub's documentation ("Validating webhook deliveries"), with the
# signature GitHub documents for it.
# pragma: allowlist nextline secret
DOCS_SECRET = b"It's a Secret to Everybody"
DOCS_BODY = b"Hello, World!"
DOCS_SIGNATURE = (
    "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"
)


def test_githubs_documented_example_verifies() -> None:
    assert compute_signature(DOCS_SECRET, DOCS_BODY) == DOCS_SIGNATURE
    assert verify_signature(DOCS_SECRET, DOCS_BODY, DOCS_SIGNATURE) is True


def test_signature_is_hmac_sha256_over_the_raw_bytes() -> None:
    body = b'{"a": 1}'
    expected = hmac.new(DOCS_SECRET, body, hashlib.sha256).hexdigest()

    assert compute_signature(DOCS_SECRET, body) == f"sha256={expected}"


@pytest.mark.parametrize(
    "body",
    [
        b"Hello, World",  # one byte missing
        b"Hello, World! ",  # one byte added
        b"hello, World!",  # one byte changed
        b"",
    ],
)
def test_any_change_to_the_body_breaks_the_signature(body: bytes) -> None:
    assert verify_signature(DOCS_SECRET, body, DOCS_SIGNATURE) is False


def test_equal_json_with_other_spacing_does_not_verify() -> None:
    # Why the check runs on the raw body: parsing and re-encoding keeps the
    # meaning but not the bytes.
    original = b'{"action":"opened"}'
    reencoded = b'{"action": "opened"}'
    signature = compute_signature(DOCS_SECRET, original)

    assert verify_signature(DOCS_SECRET, original, signature) is True
    assert verify_signature(DOCS_SECRET, reencoded, signature) is False


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "sha256=",
        DOCS_SIGNATURE.removeprefix("sha256="),  # digest without the prefix
        DOCS_SIGNATURE.upper(),
        DOCS_SIGNATURE + " ",
        DOCS_SIGNATURE[:-1],
        "sha1=" + "0" * 40,  # the legacy header format
        "sha256=" + "0" * 64,
        "sha256=\u00e9\u00e9\u00e9",  # not ASCII: must not raise
    ],
)
def test_missing_or_wrong_header_is_refused(header: str | None) -> None:
    assert verify_signature(DOCS_SECRET, DOCS_BODY, header) is False


def test_another_secret_does_not_verify() -> None:
    assert verify_signature(b"another secret", DOCS_BODY, DOCS_SIGNATURE) is False


def test_empty_secret_never_verifies() -> None:
    # An empty secret would make the signature computable by anyone.
    forged = compute_signature(b"", DOCS_BODY)

    assert verify_signature(b"", DOCS_BODY, forged) is False


def test_comparison_is_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def spy(first: bytes, second: bytes) -> bool:
        calls.append((first, second))
        return real(first, second)

    # The module calls `hmac.compare_digest`, so replacing the attribute on
    # the hmac module is what it will find.
    monkeypatch.setattr(hmac, "compare_digest", spy)

    assert verify_signature(DOCS_SECRET, DOCS_BODY, DOCS_SIGNATURE) is True
    assert verify_signature(DOCS_SECRET, DOCS_BODY, "sha256=" + "0" * 64) is False
    # Both decisions went through hmac.compare_digest, never through `==`.
    assert len(calls) == 2


# --- Unsigned headers and the envelope ---------------------------------------


@pytest.mark.parametrize("value", [DELIVERY_ID, "abcdef12", "A1b2-C3d4-E5f6", "x" * 64])
def test_well_formed_delivery_ids_are_accepted(value: str) -> None:
    assert valid_delivery_id(value) == value


@pytest.mark.parametrize(
    "value",
    [None, "", "short", "x" * 65, "has space", "new\nline", "semi;colon", "a:b:c:d:e"],
)
def test_malformed_delivery_ids_are_refused(value: str | None) -> None:
    # The id becomes part of a Redis key and of log lines.
    assert valid_delivery_id(value) is None


@pytest.mark.parametrize("value", ["ping", "pull_request", "installation"])
def test_well_formed_event_names_are_accepted(value: str) -> None:
    assert valid_event_name(value) == value


@pytest.mark.parametrize(
    "value", [None, "", "Pull_Request", "pull-request", "x" * 65, "a b", "1abc"]
)
def test_malformed_event_names_are_refused(value: str | None) -> None:
    assert valid_event_name(value) is None


def test_only_five_events_are_queued() -> None:
    assert {
        "installation",
        "installation_repositories",
        "github_app_authorization",
        "pull_request",
        "repository",
    } == HANDLED_EVENTS
    assert "ping" not in HANDLED_EVENTS


def test_envelope_keeps_ids_and_names_only() -> None:
    payload = {
        "action": "opened",
        "installation": {"id": 4242, "account": {"login": "someone"}},
        "repository": {"id": 777, "full_name": "someone/project"},
        "pull_request": {"title": "a title", "body": "a description"},
    }

    envelope = build_envelope(DELIVERY_ID, "pull_request", payload, RECEIVED_AT)

    assert envelope.model_dump() == {
        "delivery_id": DELIVERY_ID,
        "event": "pull_request",
        "action": "opened",
        "installation_id": 4242,
        "repository_id": 777,
        "received_at": RECEIVED_AT,
        # A request says nothing about authorization. Only the database does.
        "authorized_consent_id": None,
        "authorized_switch_on_number": None,
    }


def test_envelope_needs_an_arrival_time_with_a_time_zone() -> None:
    # A time without a zone cannot be compared with GitHub's timestamps.
    with pytest.raises(ValueError, match="received_at"):
        build_envelope(DELIVERY_ID, "ping", {}, RECEIVED_AT.replace(tzinfo=None))


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"action": 5, "installation": None, "repository": "x"},
        {"action": "Has Spaces", "installation": {"id": "42"}},
        {"action": "x" * 100, "installation": {"id": True}, "repository": {"id": -1}},
        {"installation": {}, "repository": {"id": 0}},
        {"installation": [1], "repository": {"id": 1.5}},
    ],
)
def test_unexpected_payload_shapes_become_none(payload: dict[str, object]) -> None:
    envelope = build_envelope(DELIVERY_ID, "pull_request", payload, RECEIVED_AT)

    assert envelope.action is None
    assert envelope.installation_id is None
    assert envelope.repository_id is None


def test_envelope_refuses_extra_fields() -> None:
    # A queued job cannot smuggle payload content through the envelope.
    with pytest.raises(ValueError, match="extra"):
        WebhookEnvelope.model_validate(
            {
                "delivery_id": DELIVERY_ID,
                "event": "ping",
                "received_at": RECEIVED_AT,
                "payload": {"a": 1},
            }
        )
