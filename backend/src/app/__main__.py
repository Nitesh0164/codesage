"""Development entry point: ``python -m app`` (or ``uv run poe dev``).

Starts uvicorn with the host and port from the settings, so the port is
defined in exactly one place.
"""

import sys
from pathlib import Path

import uvicorn
from pydantic import ValidationError

from app.core.config import Environment, get_settings
from app.core.logging import configure_logging


def main() -> None:
    try:
        settings = get_settings()
    except ValidationError as exc:
        # Print which setting is wrong and why, never its value.
        sys.stderr.write("Invalid configuration:\n")
        for error in exc.errors(include_input=False, include_url=False):
            name = ".".join(str(part) for part in error["loc"]) or "settings"
            sys.stderr.write(f"  {name}: {error['msg']}\n")
        raise SystemExit(1) from None

    configure_logging(settings.log_level, settings.log_format)

    reload = settings.app_env is Environment.LOCAL
    uvicorn.run(
        # An import string plus factory=True: uvicorn imports the module and
        # calls create_app() itself, which auto-reload needs.
        "app.main:create_app",
        factory=True,
        host=settings.api_host,
        port=settings.api_port,
        reload=reload,
        # Watch only our package, not the whole repository.
        reload_dirs=[str(Path(__file__).resolve().parent)] if reload else None,
        # No uvicorn access log: it prints the query string of every request.
        access_log=False,
        # No uvicorn log config either: configure_logging() owns the format.
        log_config=None,
    )


if __name__ == "__main__":
    main()
