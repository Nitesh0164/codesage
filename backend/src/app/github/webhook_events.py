"""What a webhook delivery is about: its headers and the few ids we keep.

Only the body is covered by the signature. The delivery id and the event
name travel in headers that GitHub does not sign, so they are checked for
shape here and treated as labels, never as proof.
"""

import re
from datetime import datetime
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict

DELIVERY_HEADER = "X-GitHub-Delivery"
EVENT_HEADER = "X-GitHub-Event"

# GitHub sends a GUID such as 72d3162e-cc78-11e3-81ab-4c9367dc0958.
_DELIVERY_ID = re.compile(r"[A-Za-z0-9-]{8,64}")
_EVENT_NAME = re.compile(r"[a-z][a-z_]{0,63}")
_ACTION = re.compile(r"[a-z][a-z_]{0,63}")

# GitHub's connection test. Answered directly, never queued.
PING_EVENT = "ping"

# The only events that are queued. Everything else is acknowledged and
# dropped: its payload is neither parsed nor stored.
HANDLED_EVENTS = frozenset(
    {
        "installation",
        "installation_repositories",
        "github_app_authorization",
        "pull_request",
        "repository",
    }
)


class WebhookEnvelope(BaseModel):
    """The label on a delivery: ids and names only, safe to log and queue."""

    # hide_input_in_errors: a validation error names the field, never the
    # rejected value, so it is safe to end up in a log.
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    delivery_id: str
    event: str
    action: str | None = None
    installation_id: int | None = None
    repository_id: int | None = None
    # When this delivery id reached us for the first time. A redelivery
    # keeps the original time, which lets handlers put events in order.
    received_at: AwareDatetime
    # What the database recorded as authorized when it arrived: our id of the
    # consent, and which switching on of the reviews. Only a worker that read
    # the stored delivery knows them; without them nothing is authorized.
    authorized_consent_id: int | None = None
    authorized_switch_on_number: int | None = None


def valid_delivery_id(value: str | None) -> str | None:
    return value if value and _DELIVERY_ID.fullmatch(value) else None


def valid_event_name(value: str | None) -> str | None:
    return value if value and _EVENT_NAME.fullmatch(value) else None


def _positive_id(container: Any) -> int | None:
    """``container["id"]`` if it is a positive integer, else ``None``."""
    if not isinstance(container, dict):
        return None
    value = container.get("id")
    # `type(...) is int` also rejects True, which is an int in Python.
    return value if type(value) is int and value > 0 else None


def build_envelope(
    delivery_id: str, event: str, payload: dict[str, Any], received_at: datetime
) -> WebhookEnvelope:
    """Pick the ids out of a verified payload. Unknown shapes become None."""
    action = payload.get("action")
    if not (isinstance(action, str) and _ACTION.fullmatch(action)):
        action = None
    return WebhookEnvelope(
        delivery_id=delivery_id,
        event=event,
        action=action,
        installation_id=_positive_id(payload.get("installation")),
        repository_id=_positive_id(payload.get("repository")),
        received_at=received_at,
    )
