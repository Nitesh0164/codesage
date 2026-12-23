"""Read-only report on webhook deliveries: ``uv run poe deliveries``.

Shows how many deliveries are waiting, processed or given up, and the
newest ones with their status. It reads ids, names of events, status words
and counts. The payload column is never read, and nothing is changed.
"""

import asyncio
import sys
from collections.abc import Callable
from datetime import datetime

from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError

from app.core.config import Settings, get_settings
from app.core.database import create_engine, create_session_factory
from app.models import DeliveryStatus
from app.repositories.webhook_deliveries import DeliveryOverview
from app.services.webhook_deliveries import DeliveryReports

Output = Callable[[str], None]


def _print(line: str) -> None:
    sys.stdout.write(line + "\n")


def _time(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else "-"


def render(overview: DeliveryOverview, out: Output) -> None:
    out("Webhook deliveries (ids and status only; payloads are never shown)")
    for status in DeliveryStatus:
        out(f"  {status.value:<10}{overview.by_status.get(status.value, 0):>6}")
    out(f"  payloads held right now: {overview.payloads_held}")
    out(f"  waiting past the 24 hour limit: {overview.overdue}")
    out(f"  oldest waiting since (UTC): {_time(overview.oldest_queued_at)}")
    if not overview.latest:
        out("No deliveries recorded.")
        return
    out(f"Newest {len(overview.latest)}:")
    out(
        f"  {'received (UTC)':<20}{'status':<11}{'result':<20}{'tries':<6}"
        f"{'event':<27}{'action':<26}delivery id"
    )
    for row in overview.latest:
        line = (
            f"  {_time(row.received_at):<20}{row.status:<11}"
            f"{row.result or '-':<20}{row.attempts:<6}{row.event:<27}"
            f"{row.action or '-':<26}{row.delivery_id}"
        )
        if row.error_type:
            line += f"  (last failure: {row.error_type})"
        out(line)


async def run(settings: Settings, out: Output = _print) -> int:
    engine = create_engine(settings)
    problem: str | None = None
    try:
        overview = await DeliveryReports(create_session_factory(engine)).overview()
    except DBAPIError as exc:
        # Only the type: a driver message may quote connection details.
        problem = type(exc.orig).__name__
    except OSError as exc:
        problem = type(exc).__name__
    finally:
        await engine.dispose()
    if problem is not None:
        out(f"The report could not be read ({problem}). It needs:")
        out("  uv run poe up           PostgreSQL")
        out("  uv run poe db-upgrade   the tables (once, and after each new migration)")
        return 3
    render(overview, out)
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
