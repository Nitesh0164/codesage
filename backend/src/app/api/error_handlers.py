"""Turns exceptions into the one JSON error shape.

Three kinds are handled here. Anything else is an unexpected bug and is
caught by RequestContextMiddleware, which answers with a generic 500.
"""

from http import HTTPStatus

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette._utils import get_route_path
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.paths import ADMIN_PATH_PREFIX
from app.api.responses import error_response
from app.core.errors import AppError, ErrorDetail

log = structlog.get_logger(__name__)

_HTTP_ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    429: "rate_limited",
    503: "service_unavailable",
}


def _request_id(request: Request) -> str | None:
    request_id = getattr(request.state, "request_id", None)
    return request_id if isinstance(request_id, str) else None


def _phrase(status_code: int) -> str:
    try:
        return HTTPStatus(status_code).phrase
    except ValueError:
        return "Error"


# FastAPI types every handler as taking a plain `Exception`. Each handler is
# only ever called with the type it was registered for; the isinstance check
# tells the type checker so, and re-raises anything unexpected.


async def _handle_app_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, AppError):
        raise exc
    # `error_code`, not `code`: the key `code` is redacted by the log pipeline.
    log.info("app_error", error_code=exc.code, status=exc.status_code)
    return error_response(
        exc.status_code,
        exc.code,
        exc.message,
        _request_id(request),
        # An error is the answer to THIS request (not signed in, not
        # allowed, not available right now). Nobody may keep a copy and
        # serve it to a later one.
        headers={**exc.headers, "Cache-Control": "no-store"},
    )


async def _handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, StarletteHTTPException):
        raise exc
    if exc.status_code == 405 and get_route_path(request.scope).startswith(
        ADMIN_PATH_PREFIX
    ):
        # A method that no route there takes, not even the last one (``TRACE``, or an
        # invented word). The framework refuses it before the check for administrators,
        # and names the methods of the address. So anybody could find the real ones.
        exc = StarletteHTTPException(404)
    code = _HTTP_ERROR_CODES.get(exc.status_code, "http_error")
    # The standard phrase ("Not Found"), not exc.detail: the reply never
    # depends on what a library or a caller put into the exception.
    return error_response(
        exc.status_code,
        code,
        _phrase(exc.status_code),
        _request_id(request),
        headers=exc.headers,
    )


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):
        raise exc
    details = [
        ErrorDetail(
            field=".".join(str(part) for part in error["loc"]),
            # Only the location and the rule. `error["input"]`, the value the
            # client sent, is deliberately left out of the response.
            message=str(error["msg"]),
        )
        for error in exc.errors()
    ]
    log.info("validation_error", fields=[detail.field for detail in details])
    return error_response(
        422,
        "validation_error",
        "The request is invalid.",
        _request_id(request),
        details=details,
    )


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _handle_app_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
