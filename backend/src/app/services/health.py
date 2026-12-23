"""Readiness: can this process reach everything it needs to do its job?

The service knows nothing about PostgreSQL or Redis. It receives named check
functions, runs them at the same time and reports which ones passed. That
keeps it trivial to test with fake checks.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

import structlog

log = structlog.get_logger(__name__)

# A check takes no arguments and raises if the dependency is unusable.
CheckFn = Callable[[], Awaitable[None]]

READINESS_TIMEOUT_SECONDS = 2.0


@dataclass(frozen=True)
class ReadinessReport:
    checks: dict[str, bool]

    @property
    def ready(self) -> bool:
        return all(self.checks.values())


async def _passes(name: str, check: CheckFn, timeout_seconds: float) -> bool:
    try:
        await asyncio.wait_for(check(), timeout=timeout_seconds)
    except Exception as exc:
        # Any failure, including a timeout, means "not ready".
        # Only the error TYPE is logged. The message may contain hosts,
        # user names or other connection details.
        log.warning("readiness_check_failed", check=name, error_type=type(exc).__name__)
        return False
    return True


async def check_readiness(
    checks: Mapping[str, CheckFn],
    timeout_seconds: float = READINESS_TIMEOUT_SECONDS,
) -> ReadinessReport:
    """Run all checks concurrently; a slow check counts as failed."""
    names = list(checks)
    results = await asyncio.gather(
        *(_passes(name, checks[name], timeout_seconds) for name in names)
    )
    return ReadinessReport(checks=dict(zip(names, results, strict=True)))
