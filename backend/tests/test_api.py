"""The HTTP surface: request ids, the error shape, health and readiness.

Requests go through the real app (middleware, handlers, routes) via an
in-process client. PostgreSQL and Redis are replaced by fake checks.
"""

import io
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel

from app.api.deps import get_readiness_checks
from app.api.middleware import RequestContextMiddleware
from app.core.config import Settings
from app.core.errors import NotFoundError
from app.main import create_app
from app.services.health import CheckFn
from support.keys import DUMMY_KEY

SettingsFactory = Callable[..., Settings]

# DUMMY, TEST-ONLY VALUE: a recognisable string the tests search the logs for.
# pragma: allowlist nextline secret
SECRET = "super-secret-detail-do-not-leak"


def _lines(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


async def _ok() -> None:
    return None


async def _fails() -> None:
    raise ConnectionError(f"could not connect: password={SECRET}")


def _use_checks(app: FastAPI, checks: dict[str, CheckFn]) -> None:
    app.dependency_overrides[get_readiness_checks] = lambda: checks


class _Item(BaseModel):
    name: str
    quantity: int


@pytest.fixture
def app(app: FastAPI) -> FastAPI:
    """The real app plus a few test-only routes that provoke errors."""

    @app.get("/test/boom")
    async def boom() -> None:
        raise RuntimeError(f"database said: {SECRET}")

    @app.get("/test/missing")
    async def missing() -> None:
        raise NotFoundError("Repository not found.")

    @app.get("/test/items/{item_id}")
    async def read_item(item_id: int) -> dict[str, int]:
        return {"item_id": item_id}

    @app.post("/test/items")
    async def create_item(item: _Item) -> _Item:
        return item

    return app


# --- Request id ----------------------------------------------------------------


async def test_every_response_carries_a_generated_request_id(
    client: httpx.AsyncClient,
) -> None:
    first = await client.get("/api/v1/health")
    second = await client.get("/api/v1/health")

    assert re.fullmatch(r"[0-9a-f]{32}", first.headers["X-Request-ID"])
    assert first.headers["X-Request-ID"] != second.headers["X-Request-ID"]


async def test_a_well_formed_incoming_request_id_is_kept(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get(
        "/api/v1/health", headers={"X-Request-ID": "trace-abc-12345678"}
    )

    assert response.headers["X-Request-ID"] == "trace-abc-12345678"


@pytest.mark.parametrize("bad", ["short", "has spaces in it", "x" * 65, "a;b|c{d}e"])
async def test_a_malformed_incoming_request_id_is_replaced(
    client: httpx.AsyncClient, bad: str
) -> None:
    response = await client.get("/api/v1/health", headers={"X-Request-ID": bad})

    assert re.fullmatch(r"[0-9a-f]{32}", response.headers["X-Request-ID"])


async def test_each_request_is_logged_once_with_its_request_id(
    client: httpx.AsyncClient, log_output: io.StringIO
) -> None:
    response = await client.get("/api/v1/health")

    (line,) = [x for x in _lines(log_output) if x["event"] == "request_finished"]
    assert line["request_id"] == response.headers["X-Request-ID"]
    assert line["method"] == "GET"
    assert line["path"] == "/api/v1/health"
    assert line["status"] == 200
    assert line["duration_ms"] >= 0


async def test_query_string_is_never_logged(
    client: httpx.AsyncClient, log_output: io.StringIO
) -> None:
    await client.get(f"/api/v1/health?code={SECRET}&state=oauth-state-value")

    assert SECRET not in log_output.getvalue()
    assert "oauth-state-value" not in log_output.getvalue()
    assert "/api/v1/health" in log_output.getvalue()


# --- Health and readiness ------------------------------------------------------


async def test_health_reports_ok_and_the_version(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/v1/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert re.fullmatch(r"\d+\.\d+\.\d+", body["version"])


async def test_health_does_not_touch_any_dependency(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    _use_checks(app, {"postgres": _fails, "redis": _fails})

    assert (await client.get("/api/v1/health")).status_code == 200


async def test_ready_is_200_when_every_check_passes(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    _use_checks(app, {"postgres": _ok, "redis": _ok})

    response = await client.get("/api/v1/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"postgres": "ok", "redis": "ok"},
    }


async def test_ready_is_503_and_names_the_failed_check(
    app: FastAPI, client: httpx.AsyncClient, log_output: io.StringIO
) -> None:
    _use_checks(app, {"postgres": _ok, "redis": _fails})

    response = await client.get("/api/v1/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"postgres": "ok", "redis": "failed"},
    }
    # Neither the client nor the log learns WHY, beyond the error type.
    assert SECRET not in response.text
    assert SECRET not in log_output.getvalue()
    (line,) = [x for x in _lines(log_output) if x["event"] == "readiness_check_failed"]
    assert (line["check"], line["error_type"]) == ("redis", "ConnectionError")


async def test_endpoints_exist_only_under_the_versioned_prefix(
    client: httpx.AsyncClient,
) -> None:
    assert (await client.get("/health")).status_code == 404
    assert (await client.get("/ready")).status_code == 404


# --- Error shape -----------------------------------------------------------------


async def test_unknown_path_returns_the_error_shape(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/v1/does-not-exist")

    assert response.status_code == 404
    assert response.json() == {
        "error": {
            "code": "not_found",
            "message": "Not Found",
            "request_id": response.headers["X-Request-ID"],
        }
    }


async def test_wrong_method_returns_405_in_the_error_shape(
    client: httpx.AsyncClient,
) -> None:
    response = await client.post("/api/v1/health")

    assert response.status_code == 405
    assert response.json()["error"]["code"] == "method_not_allowed"
    assert "GET" in response.headers["allow"]


async def test_app_error_becomes_its_status_code_and_message(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get("/test/missing")

    assert response.status_code == 404
    assert response.json()["error"] == {
        "code": "not_found",
        "message": "Repository not found.",
        "request_id": response.headers["X-Request-ID"],
    }


async def test_validation_error_names_the_field_but_not_the_value(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get(f"/test/items/{SECRET}")

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert [detail["field"] for detail in error["details"]] == ["path.item_id"]
    assert SECRET not in response.text


async def test_invalid_body_is_not_echoed_back(
    client: httpx.AsyncClient, log_output: io.StringIO
) -> None:
    response = await client.post(
        "/test/items", json={"name": {"nested": SECRET}, "quantity": SECRET}
    )

    assert response.status_code == 422
    fields = {detail["field"] for detail in response.json()["error"]["details"]}
    assert fields == {"body.name", "body.quantity"}
    assert SECRET not in response.text
    assert SECRET not in log_output.getvalue()


async def test_unhandled_error_returns_a_generic_500(
    client: httpx.AsyncClient, log_output: io.StringIO
) -> None:
    # The in-process client re-raises anything that escapes the app. Getting
    # a response at all proves the exception stopped in our middleware and
    # never reached the server, which would print its traceback and message.
    response = await client.get("/test/boom")

    assert response.status_code == 500
    assert response.json() == {
        "error": {
            "code": "internal_error",
            "message": "Internal server error.",
            "request_id": response.headers["X-Request-ID"],
        }
    }
    assert SECRET not in response.text


async def test_unhandled_error_is_logged_without_its_message(
    client: httpx.AsyncClient, log_output: io.StringIO
) -> None:
    response = await client.get("/test/boom")

    assert SECRET not in log_output.getvalue()
    lines = _lines(log_output)
    (error,) = [x for x in lines if x["event"] == "unhandled_error"]
    assert error["exc_type"] == "builtins.RuntimeError"
    assert any("boom" in frame for frame in error["exc_frames"])
    assert error["request_id"] == response.headers["X-Request-ID"]
    (finished,) = [x for x in lines if x["event"] == "request_finished"]
    assert finished["status"] == 500


# --- API docs --------------------------------------------------------------------


async def _get(app: FastAPI, path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        return await c.get(path)


async def test_docs_are_served_locally(make_settings: SettingsFactory) -> None:
    app = create_app(make_settings(app_env="local"))

    assert (await _get(app, "/api/docs")).status_code == 200
    assert (await _get(app, "/api/openapi.json")).status_code == 200


async def test_docs_are_not_served_in_production(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    app = create_app(
        make_settings(
            app_env="production",
            github_app_client_id="Iv23liTESTONLY",
            github_app_private_key_path=app_key_file,
            github_webhook_secret="w" * 32,
            app_base_url="https://codesage.example",
            token_encryption_keys=DUMMY_KEY,
        )
    )

    assert (await _get(app, "/api/docs")).status_code == 404
    assert (await _get(app, "/api/openapi.json")).status_code == 404
    assert (await _get(app, "/docs")).status_code == 404


# --- Middleware and non-HTTP events ------------------------------------------


async def test_middleware_passes_non_http_events_through_untouched() -> None:
    # Startup and shutdown reach the app as `lifespan` events through the
    # same middleware. If it treated them as requests, the app could not
    # start. They must arrive unchanged, with the original callables.
    seen: list[tuple[Any, Any, Any]] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        seen.append((scope, receive, send))

    async def receive() -> dict[str, Any]:
        return {"type": "lifespan.startup"}

    async def send(message: Any) -> None:
        return None

    scope = {"type": "lifespan"}
    await RequestContextMiddleware(inner)(scope, receive, send)

    assert seen == [(scope, receive, send)]
    assert "state" not in scope
