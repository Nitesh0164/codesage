"""Re-encrypt stored tokens with the first key: ``uv run poe rotate-encryption-keys``.

How to replace the encryption key without signing anybody out:

1. ``uv run poe new-encryption-key`` and put the new key in FRONT:
   ``TOKEN_ENCRYPTION_KEYS=<new>,<old>``. Restart the API and the worker.
   From now on new tokens are written with the new key; old rows are still
   readable through the old one.
2. Run this command. It reads every stored row, and every row that the
   first key alone cannot open is decrypted with an older key and
   encrypted again with the first.
3. When it reports that nothing is left on an older key, remove the old
   key from the setting and restart.

It prints counts, never a token, a key or a stored value. It can be run
while the application is in use, stopped half-way and run again.
"""

import asyncio
import sys
from collections.abc import Callable

from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError

from app.auth.token_cipher import TokenCipher
from app.core.config import Settings, get_settings
from app.core.database import create_engine, create_session_factory
from app.services.credentials import RotationReport, UserCredentialService

Output = Callable[[str], None]


def _print(line: str) -> None:
    sys.stdout.write(line + "\n")


def render(report: RotationReport, key_count: int, out: Output) -> None:
    out(f"Keys configured: {key_count} (the first one encrypts)")
    out(f"Rows checked:               {report.checked}")
    out(f"  already on the first key: {report.already_current}")
    out(f"  re-encrypted now:         {report.reencrypted}")
    out(f"  unreadable:               {report.unreadable}")
    if report.unreadable:
        out(
            "Unreadable rows open with none of the configured keys. They were "
            "left unchanged; those users have to sign in again."
        )
    if key_count > 1:
        out(
            "No readable row depends on an older key any more: every key "
            "but the first can be removed from TOKEN_ENCRYPTION_KEYS."
        )


async def run(settings: Settings, out: Output = _print) -> int:
    keys = settings.encryption_keys()
    if not keys:
        out("TOKEN_ENCRYPTION_KEYS is not set: there is nothing to rotate.")
        return 2
    engine = create_engine(settings)
    problem: str | None = None
    report: RotationReport | None = None
    try:
        service = UserCredentialService(
            create_session_factory(engine), TokenCipher(keys)
        )
        report = await service.rotate()
    except DBAPIError as exc:
        # Only the type: a driver message may quote connection details.
        problem = type(exc.orig).__name__
    except OSError as exc:
        problem = type(exc).__name__
    finally:
        await engine.dispose()
    if problem is not None or report is None:
        out(f"The rotation could not run ({problem}). It needs:")
        out("  uv run poe up           PostgreSQL")
        out("  uv run poe db-upgrade   the tables (once, and after each new migration)")
        out("Rows that were already re-encrypted stay re-encrypted; run it again.")
        return 3
    render(report, len(keys), out)
    return 0


def main() -> None:
    try:
        settings = get_settings()
    except ValidationError as exc:
        _print("Invalid configuration:")
        for error in exc.errors(include_input=False, include_url=False):
            name = ".".join(str(part) for part in error["loc"]) or "settings"
            _print(f"  {name}: {error['msg']}")
        raise SystemExit(1) from None
    raise SystemExit(asyncio.run(run(settings)))


if __name__ == "__main__":
    main()
