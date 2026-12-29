"""Puts a consent text into force: ``uv run poe consent-text-activate v2``.

Without a version it only shows which text the settings name and which one
is in force. With one, that text is activated, for good: consents given for
any older text never count again, on any process, whatever is configured.
Prints versions, nothing else.

Exit codes: 0 done, or nothing to do; 1 the configuration is invalid; 2 it
was refused, or the two versions differ; 3 the database cannot be reached.
"""

import asyncio
import sys
from collections.abc import Callable, Sequence

from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError

from app.core.config import Settings, get_settings
from app.core.database import create_engine, create_session_factory
from app.services.consent_activation import Activation, ConsentTextActivator

Output = Callable[[str], None]

_ANSWERS = {
    Activation.ACTIVATED: (0, "Activated. Older consents no longer count."),
    Activation.ALREADY_IN_FORCE: (0, "This text is in force already."),
    Activation.TOO_OLD: (
        2,
        "Refused: a newer text was activated. An older one never comes back; "
        "publish its wording again under a new version.",
    ),
    Activation.NOT_CONFIGURED: (
        2,
        "Refused: CONSENT_TEXT_VERSION names another version. Set it first.",
    ),
}


def _print(line: str) -> None:
    sys.stdout.write(line + "\n")


async def run(settings: Settings, version: str | None, out: Output = _print) -> int:
    engine = create_engine(settings)
    problem: str | None = None
    try:
        activator = ConsentTextActivator(
            create_session_factory(engine),
            configured_version=settings.consent_text_version,
        )
        code = 0
        if version is not None:
            code, answer = _ANSWERS[await activator.activate(version)]
            out(answer)
        status = await activator.status()
    except DBAPIError as exc:
        # Only the type: a driver message may quote connection details.
        problem = type(exc.orig).__name__
    except OSError as exc:
        problem = type(exc).__name__
    finally:
        await engine.dispose()
    if problem is not None:
        out(f"The database could not be used ({problem}). It needs:")
        out("  uv run poe up           PostgreSQL")
        out("  uv run poe db-upgrade   the tables (once, and after each new migration)")
        return 3
    out(f"configured: {status.configured}")
    out(f"in force:   {status.in_force or 'none'}")
    if not status.agree:
        out("They differ: no consent counts and no review can run.")
        return 2
    return code


def main(arguments: Sequence[str] | None = None) -> None:
    given = list(sys.argv[1:] if arguments is None else arguments)
    if len(given) > 1:
        _print("Usage: uv run poe consent-text-activate [version]")
        raise SystemExit(1)
    try:
        settings = get_settings()
    except ValidationError as exc:
        _print("Invalid configuration:")
        for error in exc.errors(include_input=False, include_url=False):
            name = ".".join(str(part) for part in error["loc"]) or "settings"
            _print(f"  {name}: {error['msg']}")
        raise SystemExit(1) from None
    raise SystemExit(asyncio.run(run(settings, given[0] if given else None)))


if __name__ == "__main__":
    main()
