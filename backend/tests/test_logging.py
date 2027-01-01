"""Logging pipeline: structure, redaction, exception sanitising."""

import io
import json
import logging
from typing import Any

import pytest
import structlog

from app.core.errors import NotFoundError
from app.core.logging import REDACTED, configure_logging

# DUMMY, TEST-ONLY VALUE: a recognisable string the tests search the logs for.
# pragma: allowlist nextline secret
SECRET = "sk-very-secret-value-do-not-log"


@pytest.fixture
def buffer() -> io.StringIO:
    stream = io.StringIO()
    configure_logging("INFO", "json", stream=stream)
    structlog.contextvars.clear_contextvars()
    return stream


def _lines(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_line_is_json_with_level_timestamp_and_logger(buffer: io.StringIO) -> None:
    structlog.get_logger("app.test").info("something_happened", repo_id=42)

    (line,) = _lines(buffer)
    assert line["event"] == "something_happened"
    assert line["level"] == "info"
    assert line["logger"] == "app.test"
    assert line["repo_id"] == 42
    assert line["timestamp"].endswith("Z")


def test_bound_context_appears_on_every_line(buffer: io.StringIO) -> None:
    structlog.contextvars.bind_contextvars(request_id="req-12345678")

    structlog.get_logger("app.test").info("first")
    logging.getLogger("some.library").warning("second")

    assert [line["request_id"] for line in _lines(buffer)] == ["req-12345678"] * 2
    structlog.contextvars.clear_contextvars()


def test_lines_below_the_configured_level_are_dropped(buffer: io.StringIO) -> None:
    structlog.get_logger("app.test").debug("too_detailed")

    assert buffer.getvalue() == ""


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "redis_password",
        "access_token",
        "Authorization",
        "api_key",
        "session_id",
        "client_secret",
        "code",
        "diff",
        "prompt",
        "content",
        "body",
        "snippet",
        "output",
        "query_string",
    ],
)
def test_values_under_sensitive_keys_are_redacted(
    buffer: io.StringIO, key: str
) -> None:
    structlog.get_logger("app.test").info("event", **{key: SECRET})

    assert SECRET not in buffer.getvalue()
    assert _lines(buffer)[0][key] == REDACTED


def test_allowed_fields_are_kept(buffer: io.StringIO) -> None:
    structlog.get_logger("app.test").info(
        "llm_call_finished",
        path="src/app/main.py",
        line_start=10,
        input_tokens=1200,
        output_tokens=300,
        status_code=200,
        error_code="not_found",
        duration_ms=12.5,
    )

    (line,) = _lines(buffer)
    assert line["path"] == "src/app/main.py"
    assert line["line_start"] == 10
    # Token COUNTS are numbers and stay; token VALUES are strings and do not.
    assert (line["input_tokens"], line["output_tokens"]) == (1200, 300)
    assert line["status_code"] == 200
    assert line["error_code"] == "not_found"
    assert line["duration_ms"] == 12.5


def test_nested_sensitive_values_are_redacted(buffer: io.StringIO) -> None:
    structlog.get_logger("app.test").info(
        "event", headers={"authorization": SECRET, "accept": "application/json"}
    )

    (line,) = _lines(buffer)
    assert line["headers"] == {"authorization": REDACTED, "accept": "application/json"}


def test_library_lines_are_redacted_too(buffer: io.StringIO) -> None:
    logging.getLogger("some.library").warning("event", extra={"ignored": 1})
    structlog.get_logger("app.test").warning("event", token=SECRET)

    assert SECRET not in buffer.getvalue()


# --- Exceptions --------------------------------------------------------------


def _raise_with_secret() -> None:
    raise ValueError(f"could not parse {SECRET}")


def test_exception_is_logged_as_type_and_location_without_its_message(
    buffer: io.StringIO,
) -> None:
    try:
        _raise_with_secret()
    except ValueError as exc:
        structlog.get_logger("app.test").error("operation_failed", exc_info=exc)

    assert SECRET not in buffer.getvalue()
    (line,) = _lines(buffer)
    assert line["exc_type"] == "builtins.ValueError"
    assert any("_raise_with_secret" in frame for frame in line["exc_frames"])
    assert "exc_info" not in line


def test_logger_exception_is_sanitised(buffer: io.StringIO) -> None:
    try:
        _raise_with_secret()
    except ValueError:
        structlog.get_logger("app.test").exception("operation_failed")

    assert SECRET not in buffer.getvalue()
    assert _lines(buffer)[0]["exc_type"] == "builtins.ValueError"


def test_exception_logged_by_a_library_is_sanitised(buffer: io.StringIO) -> None:
    try:
        _raise_with_secret()
    except ValueError:
        logging.getLogger("some.library").exception("library failed")

    assert SECRET not in buffer.getvalue()
    (line,) = _lines(buffer)
    assert line["event"] == "library failed"
    assert line["exc_type"] == "builtins.ValueError"


def test_cause_chain_lists_types_only(buffer: io.StringIO) -> None:
    try:
        try:
            _raise_with_secret()
        except ValueError as inner:
            raise RuntimeError(f"wrapped {SECRET}") from inner
    except RuntimeError as exc:
        structlog.get_logger("app.test").error("operation_failed", exc_info=exc)

    assert SECRET not in buffer.getvalue()
    assert _lines(buffer)[0]["exc_caused_by"] == ["ValueError"]


def test_app_error_message_is_kept_because_we_wrote_it(buffer: io.StringIO) -> None:
    structlog.get_logger("app.test").error(
        "operation_failed", exc_info=NotFoundError("Repository not found.")
    )

    assert _lines(buffer)[0]["exc_message"] == "Repository not found."


# --- uvicorn -----------------------------------------------------------------


def test_uvicorn_access_log_is_switched_off() -> None:
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.addHandler(logging.StreamHandler())
    access_logger.disabled = False
    access_logger.propagate = True

    configure_logging("INFO", "json", stream=io.StringIO())

    # uvicorn only writes access lines when this is true.
    assert access_logger.hasHandlers() is False
    assert access_logger.disabled is True
    assert access_logger.propagate is False


def test_uvicorn_error_lines_use_our_pipeline(buffer: io.StringIO) -> None:
    logging.getLogger("uvicorn.error").handlers = [logging.StreamHandler()]
    configure_logging("INFO", "json", stream=buffer)

    logging.getLogger("uvicorn.error").info("Application startup complete.")

    (line,) = _lines(buffer)
    assert line["event"] == "Application startup complete."
    assert line["logger"] == "uvicorn.error"


def test_the_libraries_of_the_openai_sdk_stay_quiet_at_debug() -> None:
    stream = io.StringIO()
    configure_logging("DEBUG", "json", stream=stream)

    for name in ("openai._base_client", "httpx2", "httpcore2.http11"):
        logging.getLogger(name).debug("sent %s", SECRET)
        logging.getLogger(name).info("sent %s", SECRET)
        logging.getLogger(name).warning("a warning of %s", name)

    assert SECRET not in stream.getvalue()
    assert len(_lines(stream)) == 3


@pytest.mark.parametrize(
    "library", ["httpx", "httpcore", "httpx2", "httpcore2", "openai"]
)
def test_http_client_request_lines_are_dropped(
    buffer: io.StringIO, library: str
) -> None:
    # These libraries log every outgoing request with its full URL.
    url = f"https://github.com/login/oauth/access_token?code={SECRET}"
    logging.getLogger(library).info("HTTP Request: POST %s", url)
    logging.getLogger(library).warning("connection pool is full")

    assert SECRET not in buffer.getvalue()
    assert [line["event"] for line in _lines(buffer)] == ["connection pool is full"]


def test_console_format_renders_a_readable_line() -> None:
    stream = io.StringIO()
    configure_logging("INFO", "console", stream=stream)

    structlog.get_logger("app.test").info("hello", token=SECRET)

    assert "hello" in stream.getvalue()
    assert SECRET not in stream.getvalue()


def test_a_character_the_output_cannot_hold_loses_no_line() -> None:
    """A worker on Windows with its output in a file."""
    raw = io.BytesIO()
    output = io.TextIOWrapper(raw, encoding="cp1252")
    configure_logging("INFO", "console", output)

    logging.getLogger("arq.worker").info("%s \u2190 job", "1.0s")

    output.flush()
    assert b"1.0s \\u2190 job" in raw.getvalue()


class _Broken(io.StringIO):
    def write(self, text: str) -> int:
        raise OSError("disk full")


def test_a_line_that_fails_is_not_printed_somewhere_else(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO", "console", _Broken())
    logging.getLogger("arq.worker").info("%s", "secret-argument-marker")
    captured = capsys.readouterr()
    assert captured.out + captured.err == ""
