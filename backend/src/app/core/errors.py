"""Application errors and the one JSON shape every error response uses.

Services raise an ``AppError`` subclass; the API layer turns it into

    {"error": {"code": "...", "message": "...", "request_id": "..."}}

An ``AppError`` message is written by us, for the API client. It must never
contain repository content, secrets or text copied from another exception.
"""

from typing import ClassVar

from pydantic import BaseModel


class AppError(Exception):
    """Base class for errors that are safe to show to the API client."""

    status_code: ClassVar[int] = 500
    code: ClassVar[str] = "internal_error"
    default_message: ClassVar[str] = "Internal server error."

    def __init__(self, message: str | None = None) -> None:
        self.message = message or self.default_message
        super().__init__(self.message)


class BadRequestError(AppError):
    status_code = 400
    code = "bad_request"
    default_message = "The request is not valid."


class UnauthorizedError(AppError):
    status_code = 401
    code = "unauthorized"
    default_message = "Authentication failed."


class ForbiddenError(AppError):
    status_code = 403
    code = "forbidden"
    default_message = "Not allowed."


class CsrfFailedError(ForbiddenError):
    """A state-changing request did not prove that CodeSage's own pages
    made it. The message says no more than that."""

    code = "csrf_failed"
    default_message = "The request could not be verified. Reload the page."


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "payload_too_large"
    default_message = "The request body is too large."


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"
    default_message = "Resource not found."


class ConflictError(AppError):
    status_code = 409
    code = "conflict"
    default_message = "The request conflicts with the current state."


class ServiceUnavailableError(AppError):
    status_code = 503
    code = "service_unavailable"
    default_message = "The service is temporarily unavailable."


class ErrorDetail(BaseModel):
    """One invalid field of a request. Never contains the submitted value."""

    field: str
    message: str


class ErrorBody(BaseModel):
    code: str
    message: str
    request_id: str | None = None
    details: list[ErrorDetail] | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody
