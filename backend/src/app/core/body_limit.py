"""No request may send more than a little: the routes of this API take a few words.

FastAPI reads a whole body before a route can look at it. Without a limit one request
could fill the memory of the process, and for most routes nobody has to be signed in
for that. So it is counted here, in front of everything:

- what the request announces (``Content-Length``): refused before a byte is read,
- what really arrives: an announcement may be wrong, or missing (chunked).

**The webhook is not counted here.** GitHub may send 25 MB there, and its route counts
for itself (``api.body``), before anything else looks at the body. Such paths are named
where the middleware is added.

A plain ASGI middleware, see ``api.middleware``. It has to stand inside the one that
gives a request its id and its log line.
"""

from collections.abc import Collection

import structlog
from starlette._utils import get_route_path
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.errors import (
    AppError,
    BadRequestError,
    ErrorBody,
    ErrorResponse,
    PayloadTooLargeError,
)

log = structlog.get_logger(__name__)

MAX_BODY_BYTES = 64 * 1024


class _TooLargeError(Exception):
    """Ends the reading. Whatever the app makes of it is not sent."""


class BodyLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        limit: int = MAX_BODY_BYTES,
        counted_elsewhere: Collection[str] = (),
    ) -> None:
        """``counted_elsewhere``: exact paths whose route has a limit of its own."""
        self.app = app
        self._limit = limit
        self._counted_elsewhere = frozenset(counted_elsewhere)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # The path as the router sees it: without the prefix (``root_path``) the app may
        # be served under.
        if scope["type"] != "http" or get_route_path(scope) in self._counted_elsewhere:
            await self.app(scope, receive, send)
            return
        refusal = self._announced_wrong(scope)
        if refusal is not None:
            await _answer(refusal, scope, receive, send)
            return

        received = 0
        started = False

        def refused() -> bool:
            return received > self._limit and not started

        async def counted() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self._limit:
                    raise _TooLargeError
            return message

        async def send_unless_refused(message: Message) -> None:
            nonlocal started
            # FastAPI turns any error while reading into a 400 of its own.
            if not refused():
                started = True
                await send(message)

        try:
            await self.app(scope, counted, send_unless_refused)
        except Exception:
            if not refused():
                raise
        if refused():
            await _answer(PayloadTooLargeError(), scope, receive, send)

    def _announced_wrong(self, scope: Scope) -> AppError | None:
        for name, value in scope["headers"]:
            if name.lower() != b"content-length":
                continue
            # bytes: only 0 to 9 are digits here.
            if not value.isdigit():
                return BadRequestError("Invalid Content-Length header.")
            digits = value.lstrip(b"0") or b"0"
            # Python refuses to read a number of thousands of digits.
            if len(digits) > 18 or int(digits) > self._limit:
                return PayloadTooLargeError()
        return None


async def _answer(error: AppError, scope: Scope, receive: Receive, send: Send) -> None:
    # Neither the size nor the body: both are what somebody sent.
    log.info("request_body_refused", error_code=error.code, status=error.status_code)
    request_id = scope.get("state", {}).get("request_id")
    body = ErrorResponse(
        error=ErrorBody(code=error.code, message=error.message, request_id=request_id)
    )
    response = JSONResponse(
        body.model_dump(exclude_none=True),
        status_code=error.status_code,
        headers={"Cache-Control": "no-store"},
    )
    await response(scope, receive, send)
