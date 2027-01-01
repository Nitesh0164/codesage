"""Structured logging with structlog.

Every log line is a set of key/value pairs (an "event dict"), rendered as
JSON in production and as a readable line locally.

Two safety nets run on EVERY line, including lines from libraries:

- ``sanitize_exception`` replaces an exception by its type and code
  locations. The exception *message* is dropped, because messages routinely
  contain the data that caused the error (SQL values, file content, tokens).
- ``redact_sensitive_fields`` blanks values whose key looks like a secret or
  like content (``password``, ``token``, ``code``, ``diff``, ``prompt`` ...).

Rule from CLAUDE.md: log ids, paths, line numbers, token counts, durations.
Never code, diffs, prompts or model output.
"""

import io
import logging
import sys
from collections.abc import Mapping
from typing import TextIO

import structlog
from structlog.typing import EventDict, Processor, WrappedLogger

from app.core.errors import AppError

REDACTED = "[REDACTED]"

# A key that CONTAINS one of these holds a secret.
_SECRET_KEY_PARTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "cookie",
    "api_key",
    "apikey",
    "credential",
    "private_key",
    "session",
    # The keys that encrypt stored user tokens, and the CSRF token.
    "encryption_key",
    "fernet",
    "csrf",
)

# A key that IS one of these holds content that must not be logged.
_CONTENT_KEYS = frozenset(
    {
        "code",
        "diff",
        "patch",
        "prompt",
        "content",
        "body",
        "snippet",
        "output",
        "query",
        "query_string",
        "source",
        "text",
    }
)

# Libraries whose INFO lines contain full URLs.
_QUIET_LOGGERS = ("httpx", "httpcore", "httpx2", "httpcore2", "openai")

_MAX_FRAMES = 12
_MAX_CAUSES = 5


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in _CONTENT_KEYS or any(
        part in lowered for part in _SECRET_KEY_PARTS
    )


def _redact(key: str, value: object) -> object:
    # Numbers are always safe to log: `input_tokens=1200` is a count, not a
    # token. Booleans and None carry no content either.
    if value is None or isinstance(value, bool | int | float):
        return value
    if _is_sensitive_key(key):
        return REDACTED
    if isinstance(value, Mapping):
        return {str(k): _redact(str(k), v) for k, v in value.items()}
    return value


def redact_sensitive_fields(
    _logger: WrappedLogger, _method: str, event_dict: EventDict
) -> EventDict:
    """structlog processor: blank values under sensitive keys."""
    for key in list(event_dict):
        # `event` is the message; keys starting with `_` belong to structlog.
        if key == "event" or key.startswith("_"):
            continue
        event_dict[key] = _redact(key, event_dict[key])
    return event_dict


def describe_exception(exc: BaseException) -> dict[str, object]:
    """Describe an exception without its message or local variables.

    Returns the exception type, where it happened (module, line, function)
    and the types of the exceptions that caused it.
    """
    frames: list[str] = []
    traceback = exc.__traceback__
    while traceback is not None:
        frame = traceback.tb_frame
        module = frame.f_globals.get("__name__", "?")
        frames.append(f"{module}:{traceback.tb_lineno} in {frame.f_code.co_name}")
        traceback = traceback.tb_next

    causes: list[str] = []
    cause = exc.__cause__ or exc.__context__
    while cause is not None and len(causes) < _MAX_CAUSES:
        causes.append(type(cause).__qualname__)
        cause = cause.__cause__ or cause.__context__

    description: dict[str, object] = {
        "exc_type": f"{type(exc).__module__}.{type(exc).__qualname__}",
        "exc_frames": frames[-_MAX_FRAMES:],
    }
    if causes:
        description["exc_caused_by"] = causes
    if isinstance(exc, AppError):
        # The only message we keep: AppError messages are written by us.
        description["exc_message"] = exc.message
    return description


def sanitize_exception(
    _logger: WrappedLogger, _method: str, event_dict: EventDict
) -> EventDict:
    """structlog processor: replace `exc_info` by a safe description."""
    exc_info = event_dict.pop("exc_info", None)
    # A formatted stack would show source lines. Drop it.
    event_dict.pop("stack_info", None)

    exc: BaseException | None
    if isinstance(exc_info, BaseException):
        exc = exc_info
    elif isinstance(exc_info, tuple):
        exc = exc_info[1]
    elif exc_info:
        # `exc_info=True` means "the exception being handled right now".
        exc = sys.exc_info()[1]
    else:
        exc = None

    if exc is not None:
        event_dict.update(describe_exception(exc))
    return event_dict


def configure_logging(
    level: str = "INFO",
    log_format: str = "console",
    stream: TextIO | None = None,
) -> None:
    """Route structlog AND standard-library logging through one pipeline.

    Libraries (uvicorn, SQLAlchemy, redis) log through the standard library.
    Sending them through the same processors means the two safety nets above
    apply to their lines as well.
    """
    shared: list[Processor] = [
        # Adds values bound for the current request, e.g. request_id.
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        sanitize_exception,
        redact_sensitive_fields,
    ]

    renderer: Processor
    if log_format == "json":
        renderer = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=False)

    formatter = structlog.stdlib.ProcessorFormatter(
        # Lines that did not come from structlog get the same treatment.
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
        ],
    )
    output = stream or sys.stdout
    if isinstance(output, io.TextIOWrapper):
        # Written to a file on Windows, the output cannot hold every character. arq
        # writes arrows, and each such line was lost.
        output.reconfigure(errors="backslashreplace")
    # For a line that fails all the same, Python would print its arguments to stderr,
    # past everything that removes secrets here.
    logging.raiseExceptions = False
    handler = logging.StreamHandler(output)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)

    # uvicorn installs its own handlers. Remove them so its lines reach the
    # root handler above instead of being printed in a second format.
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers = []
        uvicorn_logger.propagate = True

    # uvicorn's access log prints the full request line INCLUDING the query
    # string, where OAuth codes travel. It is switched off for good; the
    # request middleware logs method, path and status instead.
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers = []
    access_logger.propagate = False
    access_logger.disabled = True

    # HTTP client libraries log every request at INFO with its full URL,
    # query string included. CodeSage will call GitHub and OpenAI through
    # them, so they only get to speak from WARNING upwards.
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *shared,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
