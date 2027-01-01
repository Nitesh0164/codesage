"""The worker for the sandbox: ``python -m app.jobs.sandbox_worker``
(``uv run poe sandbox-worker``).

A process of its own, with a queue of its own. It is the only one that talks to Docker,
and whoever may do that is root on the machine. So no other worker needs that right, and
where this one does not run, nothing is ever executed.

It runs one test at a time. Without Docker it stays up, says so in the log every minute
and takes no work.

A repair is a call to a model, so the budget lives here as in
``app.jobs.review_worker``:
an answer whose cost could not be stored is kept in the memory of this process.
Reservations that nobody closed are cleaned up over there.
"""

import asyncio
import contextlib
from typing import Any

import structlog
from arq.cron import cron
from arq.worker import Worker, func

from app.core.config import Settings, get_settings
from app.core.database import create_engine, create_session_factory
from app.core.logging import configure_logging
from app.github.app_auth import build_github_app_auth
from app.github.pulls import GitHubPulls
from app.github.rate_limit import RateLimits
from app.jobs.budget import (
    BUDGET_SETTLER,
    UNSAVED_ANSWERS,
    keep_storing,
    store_before_the_end,
)
from app.jobs.queue import (
    SANDBOX_JOB_NAME,
    SANDBOX_QUEUE,
    SANDBOX_RECOVERY_JOB_NAME,
    deserialize_job,
    redis_settings_from,
    serialize_job,
)
from app.jobs.sandbox import SANDBOX_RUNS, recover_sandbox, run_generated_tests
from app.jobs.worker import JOB_TIMEOUT_SECONDS, MAX_TRIES
from app.llm.client import LlmClient, RunStage
from app.llm.openai_provider import build_live_provider
from app.llm.tracing import build_tracer
from app.repositories.budgets import BudgetLimits
from app.sandbox.docker_engine import connect
from app.sandbox.specs import runtime_for
from app.services.budget import UnsavedAnswers
from app.services.budget_reserve import BudgetGate
from app.services.budget_settle import BudgetSettler
from app.services.consents import ConsentService
from app.services.sandbox_runs import EXECUTION_TIMEOUT, SandboxRuns

log = structlog.stdlib.get_logger(__name__)

LIVE_PROVIDER = "live_provider"
TRACER = "tracer"

# It limits itself (``EXECUTION_TIMEOUT``), then removes its container and writes down
# how it ended.
SANDBOX_TIMEOUT_SECONDS = int(EXECUTION_TIMEOUT.total_seconds()) + 180
# One execution (``SandboxRuns`` sees to that), one that is told so, and the sweep.
MAX_PARALLEL_JOBS = 3


async def startup(ctx: dict[str, Any]) -> None:
    """Build what the jobs need, once per process. Nothing is connected here, neither
    to Docker."""
    settings: Settings = ctx["settings"]
    # Nobody would notice otherwise that a server runs the tests without gVisor.
    log.info(
        "sandbox_worker_started",
        app_env=settings.app_env.value,
        runtime=runtime_for(settings.app_env),
    )
    # First: without the key that it needs this ends the start. None as long as real
    # calls are off. Nothing connects before the first call.
    live_provider = build_live_provider(settings)
    ctx[LIVE_PROVIDER] = live_provider
    consent_service = ConsentService(text_version=settings.consent_text_version)
    # One for the whole process: what GitHub tells one client, all of them respect.
    github_limits = RateLimits(ctx["redis"])
    github_auth = build_github_app_auth(settings, ctx["redis"], limits=github_limits)
    engine = create_engine(settings)
    ctx["db_engine"] = engine
    session_factory = create_session_factory(engine)
    # Gate and settler share ``unsaved``.
    unsaved = UnsavedAnswers()
    ctx[UNSAVED_ANSWERS] = unsaved
    settler = BudgetSettler(session_factory, unsaved=unsaved)
    ctx[BUDGET_SETTLER] = settler
    tracer = build_tracer(settings)
    ctx[TRACER] = tracer
    if tracer is not None:
        tracer.start()
    client = LlmClient(
        session_factory,
        settings,
        gate=BudgetGate(
            session_factory,
            limits=BudgetLimits(
                global_day=settings.budget_global_daily_usd,
                global_month=settings.budget_global_monthly_usd,
                account_month=settings.budget_account_monthly_usd,
            ),
            unsaved=unsaved,
        ),
        settler=settler,
        text_version=consent_service.current_version,
        live_provider=live_provider,
        tracer=tracer,
        # The review is over when this begins. Only tests, and only what the sandbox
        # itself may do.
        stage=RunStage.SANDBOX,
    )
    ctx[SANDBOX_RUNS] = (
        None
        if github_auth is None
        else SandboxRuns(
            session_factory,
            settings,
            connect=connect,
            auth=github_auth,
            pulls=GitHubPulls(limits=github_limits),
            ask=client.ask,
            text_version=consent_service.current_version,
        )
    )
    ctx["keep_storing"] = asyncio.create_task(keep_storing(settler))


async def shutdown(ctx: dict[str, Any]) -> None:
    """arq has cancelled and awaited the running jobs before this: the container is
    removed, and its rows say ``interrupted``."""
    storing: asyncio.Task[None] | None = ctx.get("keep_storing")
    if storing is not None:
        storing.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await storing
        await store_before_the_end(ctx[BUDGET_SETTLER], ctx[UNSAVED_ANSWERS])
    # The money first.
    tracer = ctx.get(TRACER)
    if tracer is not None:
        await tracer.aclose()
    provider = ctx.get(LIVE_PROVIDER)
    if provider is not None:
        await provider.aclose()
    engine = ctx.get("db_engine")
    if engine is not None:
        await engine.dispose()


def build_sandbox_worker(settings: Settings, *, burst: bool = False) -> Worker:
    """``burst=True`` stops when the queue is empty (used by the tests)."""
    return Worker(
        functions=[
            func(
                run_generated_tests,
                name=SANDBOX_JOB_NAME,
                timeout=SANDBOX_TIMEOUT_SECONDS,
                max_tries=MAX_TRIES,
                keep_result=0,
            ),
        ],
        cron_jobs=[
            cron(
                recover_sandbox,
                name=SANDBOX_RECOVERY_JOB_NAME,
                second=20,
                run_at_startup=True,
                timeout=JOB_TIMEOUT_SECONDS,
                max_tries=MAX_TRIES,
                keep_result=0,
            ),
        ],
        queue_name=SANDBOX_QUEUE,
        redis_settings=redis_settings_from(settings),
        job_serializer=serialize_job,
        job_deserializer=deserialize_job,
        max_jobs=MAX_PARALLEL_JOBS,
        max_tries=MAX_TRIES,
        keep_result=0,
        burst=burst,
        ctx={"settings": settings},
        on_startup=startup,
        on_shutdown=shutdown,
    )


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    worker = build_sandbox_worker(settings)
    # Ctrl+C on Windows, see ``worker.main``.
    with contextlib.suppress(KeyboardInterrupt):
        worker.run()


if __name__ == "__main__":
    main()
