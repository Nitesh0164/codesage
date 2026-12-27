"""Request context middleware: request id, timing, one log line, last-resort
error handling.

Written as a plain ASGI middleware. ASGI is the interface between the server
(uvicorn) and the app: the server calls ``app(scope, receive, send)`` once per
request. ``scope`` describes the request, ``receive`` reads the body and
``send`` writes the response. A middleware is an app that wraps another app.
"""

import re
import time
import uuid

import structlog
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.paths import API_PATH_PREFIX
from app.api.responses import error_response

log = structlog.get_logger(__name__)

REQUEST_ID_HEADER = "X-Request-ID"

# A caller may supply its own id, but only if it is harmless. Anything else
# (spaces, newlines, very long values) could forge or break log lines.
_SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{8,64}")


def _request_id_from(scope: Scope) -> str:
    supplied = Headers(scope=scope).get(REQUEST_ID_HEADER, "")
    if _SAFE_REQUEST_ID.fullmatch(supplied):
        return supplied
    return uuid.uuid4().hex


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            # Startup/shutdown events and websockets pass through untouched.
            await self.app(scope, receive, send)
            return

        request_id = _request_id_from(scope)
        # Readable later as `request.state.request_id`.
        scope.setdefault("state", {})["request_id"] = request_id

        # Context variables are per request: every log line written while
        # this request is handled automatically carries its request_id.
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)

        started_at = time.perf_counter()
        status_code = 500
        response_started = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                headers = MutableHeaders(scope=message)
                headers[REQUEST_ID_HEADER] = request_id
                # Answers of the API are personal or can change at any
                # moment, and that includes the refusals: the 404 for a
                # repository may be a 200 after the next access sync. Set
                # HERE because a header a route puts on its answer is lost
                # when the route ends with an error instead.
                if (
                    scope["path"].startswith(API_PATH_PREFIX)
                    and "cache-control" not in headers
                ):
                    headers["Cache-Control"] = "no-store"
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception as exc:
            # Last resort for errors no handler dealt with. The exception
            # stops HERE: if it travelled on, the server would print its full
            # traceback and message, bypassing our log rules.
            log.error("unhandled_error", exc_info=exc)
            if not response_started:
                response = error_response(
                    500, "internal_error", "Internal server error.", request_id
                )
                await response(scope, receive, send_with_request_id)
        finally:
            log.info(
                "request_finished",
                method=scope["method"],
                # The path only. The query string is never logged: OAuth
                # codes and state values travel there.
                path=scope["path"],
                status=status_code,
                duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
            )
            structlog.contextvars.clear_contextvars()
