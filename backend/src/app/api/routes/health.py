"""Liveness and readiness endpoints.

- ``/health`` (liveness): "the process is running". Touches no dependency,
  so a database outage never makes an orchestrator restart a healthy process.
- ``/ready`` (readiness): "the process can do its job right now". Checks
  PostgreSQL and Redis. 503 tells a proxy to stop sending traffic for now.
"""

from collections.abc import Mapping
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel

from app import __version__
from app.api.deps import get_readiness_checks
from app.services.health import CheckFn, check_readiness

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: Literal["ok"]
    version: str


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    # Only "ok" or "failed" per dependency. Why a check failed is in the
    # server log, never in the response.
    checks: dict[str, Literal["ok", "failed"]]


@router.get("/health")
async def health() -> HealthResponse:
    return HealthResponse(status="ok", version=__version__)


@router.get(
    "/ready",
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadinessResponse}},
)
async def ready(
    response: Response,
    checks: Annotated[Mapping[str, CheckFn], Depends(get_readiness_checks)],
) -> ReadinessResponse:
    report = await check_readiness(checks)
    if not report.ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse(
        status="ready" if report.ready else "not_ready",
        checks={
            name: "ok" if passed else "failed" for name, passed in report.checks.items()
        },
    )
