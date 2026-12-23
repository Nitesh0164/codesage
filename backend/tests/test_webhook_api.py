"""The HTTP side of the webhook endpoint: the body limit, status codes and
the error shape. The service uses in-memory fakes; no Redis is needed."""

import io
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr, ValidationError

from app.api.body import read_limited_body
from app.api.deps import get_webhook_service
from app.core.config import Settings
from app.core.errors import BadRequestError, PayloadTooLargeError
from app.core.logging import configure_logging
from app.main import create_app
from app.services.webhooks import WebhookService
from support.webhooks import (
    DELIVERY_ID,
    PAYLOAD_MARKER,
    WEBHOOK_SECRET,
    FakeIntake,
    FakeJobQueue,
    payload_bytes,
    signed_headers,
)

SettingsFactory = Callable[..., Settings]

URL = "/webhooks/github"
LIMIT = 2048


@pytest.fixture
def queue() -> FakeJobQueue:
    return FakeJobQueue()


@pytest.fixture
def webhook_app(make_settings: SettingsFactory, queue: FakeJobQueue) -> FastAPI:
    app = create_app(
        make_settings(
            github_webhook_secret=WEBHOOK_SECRET, webhook_max_body_bytes=LIMIT
        )
    )
    service = WebhookService(
        secret=SecretStr(WEBHOOK_SECRET),
        intake=FakeIntake(),  # type: ignore[arg-type]
        queue=queue,  # type: ignore[arg-type]
    )
    app.dependency_overrides[get_webhook_service] = lambda: service
    return app


@pytest.fixture
async def api(webhook_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=webhook_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        yield http_client


# --- Answers -----------------------------------------------------------------


async def test_signed_delivery_is_answered_with_202(
    api: httpx.AsyncClient, queue: FakeJobQueue
) -> None:
    body = payload_bytes()

    response = await api.post(URL, content=body, headers=signed_headers(body))

    assert response.status_code == 202
    assert response.json() == {"status": "accepted", "delivery_id": DELIVERY_ID}
    assert len(queue.jobs) == 1
    # The answer says nothing about the payload.
    assert PAYLOAD_MARKER not in response.text


async def test_duplicate_ping_and_ignored_are_202_too(
    api: httpx.AsyncClient, queue: FakeJobQueue
) -> None:
    body = payload_bytes()
    await api.post(URL, content=body, headers=signed_headers(body))

    duplicate = await api.post(URL, content=body, headers=signed_headers(body))
    ping = await api.post(URL, content=body, headers=signed_headers(body, "ping"))
    ignored = await api.post(URL, content=body, headers=signed_headers(body, "star"))

    assert [duplicate.status_code, ping.status_code, ignored.status_code] == [202] * 3
    assert [r.json()["status"] for r in (duplicate, ping, ignored)] == [
        "duplicate",
        "pong",
        "ignored",
    ]
    assert len(queue.jobs) == 1


async def test_header_names_are_case_insensitive(api: httpx.AsyncClient) -> None:
    body = payload_bytes()
    headers = {name.lower(): value for name, value in signed_headers(body).items()}

    assert (await api.post(URL, content=body, headers=headers)).status_code == 202


async def test_unsigned_request_is_a_401_in_the_common_error_shape(
    api: httpx.AsyncClient, queue: FakeJobQueue
) -> None:
    body = payload_bytes()
    headers = signed_headers(body)
    del headers["X-Hub-Signature-256"]

    response = await api.post(URL, content=body, headers=headers)

    assert response.status_code == 401
    error = response.json()["error"]
    assert error["code"] == "unauthorized"
    assert error["message"] == "Invalid webhook signature."
    assert error["request_id"] == response.headers["X-Request-ID"]
    assert queue.jobs == []


async def test_tampered_body_is_a_401(api: httpx.AsyncClient) -> None:
    body = payload_bytes()

    response = await api.post(URL, content=body + b" ", headers=signed_headers(body))

    assert response.status_code == 401


async def test_signed_non_json_body_is_a_400(api: httpx.AsyncClient) -> None:
    body = b"payload=%7B%22action%22%3A%22opened%22%7D"  # form encoding

    response = await api.post(URL, content=body, headers=signed_headers(body))

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_request"


async def test_only_post_is_allowed(api: httpx.AsyncClient) -> None:
    assert (await api.get(URL)).status_code == 405


async def test_endpoint_is_not_under_the_versioned_api_prefix(
    api: httpx.AsyncClient,
) -> None:
    body = payload_bytes()

    response = await api.post(
        "/api/v1/webhooks/github", content=body, headers=signed_headers(body)
    )

    assert response.status_code == 404


# --- Not configured ----------------------------------------------------------


async def test_without_a_secret_the_endpoint_accepts_nothing(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    # `app` is built from settings without GITHUB_WEBHOOK_SECRET.
    body = payload_bytes()

    response = await client.post(URL, content=body, headers=signed_headers(body))

    assert response.status_code == 503
    assert response.json()["error"]["message"] == "GitHub webhooks are not configured."


async def test_without_a_secret_even_an_empty_signature_is_refused(
    client: httpx.AsyncClient,
) -> None:
    # The classic mistake: HMAC with an empty key is computable by anyone.
    body = payload_bytes()
    headers = signed_headers(body, secret="")

    assert (await client.post(URL, content=body, headers=headers)).status_code == 503


# --- Body size limit ---------------------------------------------------------


async def test_body_at_the_limit_is_read_and_one_byte_more_is_refused(
    api: httpx.AsyncClient,
) -> None:
    at_limit = b'{"a":"' + b"x" * (LIMIT - 8) + b'"}'
    over_limit = b'{"a":"' + b"x" * (LIMIT - 7) + b'"}'
    assert (len(at_limit), len(over_limit)) == (LIMIT, LIMIT + 1)

    accepted = await api.post(
        URL, content=at_limit, headers=signed_headers(at_limit, "ping")
    )
    refused = await api.post(
        URL, content=over_limit, headers=signed_headers(over_limit, "ping")
    )

    assert accepted.status_code == 202
    assert refused.status_code == 413
    assert refused.json()["error"]["code"] == "payload_too_large"


class _FakeRequest:
    """A request whose body arrives in chunks, counting what was consumed."""

    def __init__(self, chunks: list[bytes], content_length: str | None = None) -> None:
        self.headers = (
            {} if content_length is None else {"content-length": content_length}
        )
        self._chunks = chunks
        self.consumed = 0

    async def stream(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.consumed += 1
            yield chunk


async def _read(request: _FakeRequest, limit: int) -> bytes:
    return await read_limited_body(request, limit)  # type: ignore[arg-type]


async def test_declared_oversize_is_refused_before_reading_anything() -> None:
    request = _FakeRequest([b"x" * 100] * 50, content_length="5000")

    with pytest.raises(PayloadTooLargeError):
        await _read(request, limit=1000)

    assert request.consumed == 0


async def test_oversize_without_content_length_stops_while_reading() -> None:
    # A chunked upload declares no size. 1000 chunks of 100 bytes are on
    # offer; reading must stop as soon as the limit is passed.
    request = _FakeRequest([b"x" * 100] * 1000)

    with pytest.raises(PayloadTooLargeError):
        await _read(request, limit=1000)

    assert request.consumed == 11


async def test_lying_content_length_does_not_get_around_the_limit() -> None:
    request = _FakeRequest([b"x" * 100] * 1000, content_length="10")

    with pytest.raises(PayloadTooLargeError):
        await _read(request, limit=1000)

    assert request.consumed == 11


async def test_body_within_the_limit_is_returned_whole() -> None:
    request = _FakeRequest([b"ab", b"", b"cd"], content_length="4")

    assert await _read(request, limit=4) == b"abcd"


@pytest.mark.parametrize("value", ["-5", "abc", "1e3", "", " 10"])
async def test_malformed_content_length_is_a_400(value: str) -> None:
    with pytest.raises(BadRequestError, match="Content-Length"):
        await _read(_FakeRequest([b"x"], content_length=value), limit=1000)


# --- Settings ----------------------------------------------------------------


def test_webhook_settings_defaults(make_settings: SettingsFactory) -> None:
    settings = make_settings()

    assert settings.github_webhook_secret is None
    assert settings.webhook_max_body_bytes == 1024 * 1024


def test_short_webhook_secret_is_rejected_without_echoing_it(
    make_settings: SettingsFactory,
) -> None:
    short = "short-recognisable-secret"

    with pytest.raises(ValidationError) as caught:
        make_settings(github_webhook_secret=short)

    assert "must be at least 32 characters" in str(caught.value)
    assert short not in str(caught.value)


def test_webhook_secret_is_hidden_when_settings_are_printed(
    make_settings: SettingsFactory,
) -> None:
    settings = make_settings(github_webhook_secret=WEBHOOK_SECRET)

    assert WEBHOOK_SECRET not in repr(settings)
    assert WEBHOOK_SECRET not in str(settings.model_dump())


def test_empty_webhook_secret_means_not_configured(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "")

    assert make_settings().github_webhook_secret is None


def test_production_requires_the_webhook_secret(
    make_settings: SettingsFactory, app_key_file: Any
) -> None:
    with pytest.raises(ValidationError, match="GITHUB_WEBHOOK_SECRET is required"):
        make_settings(
            app_env="production",
            github_app_client_id="Iv23liTESTONLY",
            github_app_private_key_path=app_key_file,
        )


@pytest.mark.parametrize("value", [0, 1023, 25 * 1024 * 1024 + 1])
def test_body_limit_outside_its_range_is_rejected(
    make_settings: SettingsFactory, value: int
) -> None:
    # GitHub never sends more than 25 MB, so a larger limit protects nothing.
    with pytest.raises(ValidationError):
        make_settings(webhook_max_body_bytes=value)


# --- Request log -------------------------------------------------------------


async def test_request_log_has_path_and_status_but_no_body_or_signature(
    api: httpx.AsyncClient, webhook_app: FastAPI
) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    body = payload_bytes()
    headers = signed_headers(body)

    await api.post(URL, content=body, headers=headers)

    logged = buffer.getvalue()
    assert "/webhooks/github" in logged
    assert PAYLOAD_MARKER not in logged
    assert headers["X-Hub-Signature-256"] not in logged
    assert WEBHOOK_SECRET not in logged
