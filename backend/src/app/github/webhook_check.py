"""Manual check of the webhook endpoint: ``uv run poe webhook-check``.

Sends SYNTHETIC requests to the API running on this machine and checks each
answer. Nothing here comes from GitHub and nothing is sent to GitHub: the
requests are built here, signed with the webhook secret from the settings,
and posted to 127.0.0.1.

The secret is used for signing only. It is never printed.
"""

import http.client
import json
import sys
import uuid
from dataclasses import dataclass

from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.github.webhook_events import DELIVERY_HEADER, EVENT_HEADER
from app.github.webhook_signature import SIGNATURE_HEADER, compute_signature

WEBHOOK_PATH = "/webhooks/github"
# An action no handler will ever act on: the job runs and does nothing.
SYNTHETIC_ACTION = "codesage_synthetic_check"
TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class Answer:
    status_code: int
    status: str | None


def _print(line: str = "") -> None:
    sys.stdout.write(line + "\n")


def post(settings: Settings, body: bytes, headers: dict[str, str]) -> Answer:
    # Always this machine, whatever API_HOST says (0.0.0.0 means "listen on
    # every interface" and is not an address to connect to).
    connection = http.client.HTTPConnection(
        "127.0.0.1", settings.api_port, timeout=TIMEOUT_SECONDS
    )
    try:
        connection.request(
            "POST",
            WEBHOOK_PATH,
            body=body,
            headers={"Content-Type": "application/json", **headers},
        )
        response = connection.getresponse()
        text = response.read()
    finally:
        connection.close()
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    status = data.get("status") if isinstance(data, dict) else None
    return Answer(response.status, status if isinstance(status, str) else None)


def signed_headers(
    secret: bytes, body: bytes, event: str, delivery_id: str
) -> dict[str, str]:
    return {
        SIGNATURE_HEADER: compute_signature(secret, body),
        EVENT_HEADER: event,
        DELIVERY_HEADER: delivery_id,
    }


def run() -> int:
    try:
        settings = get_settings()
    except ValidationError as exc:
        _print("Invalid configuration:")
        for error in exc.errors(include_input=False, include_url=False):
            name = ".".join(str(part) for part in error["loc"]) or "settings"
            _print(f"  {name}: {error['msg']}")
        return 1
    if settings.github_webhook_secret is None:
        _print("GITHUB_WEBHOOK_SECRET is not set in .env. Set it and restart the API.")
        return 2
    secret = settings.github_webhook_secret.get_secret_value().encode("utf-8")

    body = json.dumps(
        {"action": SYNTHETIC_ACTION, "zen": "synthetic CodeSage check"}
    ).encode("utf-8")
    delivery_id = str(uuid.uuid4())
    queued = signed_headers(secret, body, "installation", delivery_id)
    oversized = b" " * (settings.webhook_max_body_bytes + 1)

    # (description, body, headers, expected status code, expected "status")
    steps: list[tuple[str, bytes, dict[str, str], int, str | None]] = [
        (
            "ping, signed",
            body,
            signed_headers(secret, body, "ping", str(uuid.uuid4())),
            202,
            "pong",
        ),
        ("handled event, signed", body, queued, 202, "accepted"),
        ("the same delivery again", body, queued, 202, "duplicate"),
        (
            "unhandled event, signed",
            body,
            signed_headers(secret, body, "star", str(uuid.uuid4())),
            202,
            "ignored",
        ),
        (
            "body changed after signing",
            body + b" ",
            signed_headers(secret, body, "installation", str(uuid.uuid4())),
            401,
            None,
        ),
        (
            "no signature",
            body,
            {EVENT_HEADER: "installation", DELIVERY_HEADER: str(uuid.uuid4())},
            401,
            None,
        ),
        (
            "signed, but no delivery id",
            body,
            {SIGNATURE_HEADER: compute_signature(secret, body), EVENT_HEADER: "ping"},
            400,
            None,
        ),
        (
            "body one byte over the limit",
            oversized,
            signed_headers(secret, oversized, "installation", str(uuid.uuid4())),
            413,
            None,
        ),
    ]

    _print(f"Synthetic requests to http://127.0.0.1:{settings.api_port}{WEBHOOK_PATH}")
    failures = 0
    for number, (description, payload, headers, code, status) in enumerate(steps, 1):
        try:
            answer = post(settings, payload, headers)
        except OSError as exc:
            if number == 1:
                _print(f"The API does not answer ({type(exc).__name__}).")
                _print("Start it first: uv run poe up, then uv run poe dev")
                return 3
            # A server may close the connection while an oversized body is
            # still being sent; the refusal itself is what counts.
            answer = Answer(code if code == 413 else 0, None)
        ok = answer.status_code == code and (status is None or answer.status == status)
        failures += not ok
        shown = f"{answer.status_code}" + (f" {answer.status}" if answer.status else "")
        _print(f"{number}. {'PASS' if ok else 'FAIL'}  {description}: {shown}")

    if failures:
        _print(f"{failures} of {len(steps)} checks failed.")
        return 4
    _print(f"All {len(steps)} checks passed. Delivery id of the queued job:")
    _print(f"  {delivery_id}")
    _print("Run the worker (uv run poe worker) to see it finish this job with")
    _print("result=ignored_action: the synthetic action is one no handler acts on.")
    _print("Its record (ids and status, no payload): uv run poe deliveries")
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
