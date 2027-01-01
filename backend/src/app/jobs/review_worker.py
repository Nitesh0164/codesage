"""The worker for reviews: ``python -m app.jobs.review_worker``
(``uv run poe review-worker``).

A process of its own, next to ``app.jobs.worker``. A review takes minutes and a lot of
the processor; webhooks must not wait for it. It reads a queue of its own.

The budget lives here as well, because only reviews spend money: an answer whose
cost could not be stored is kept in the memory of the process that got it
(``UnsavedAnswers``), and the clean-up has to know about it.
"""

import asyncio
import contextlib
from typing import Any

from arq.cron import cron
from arq.worker import Worker, func

from app.core.config import Settings, get_settings
from app.core.database import create_engine, create_session_factory
from app.core.logging import configure_logging
from app.github.app_auth import build_github_app_auth
from app.github.pulls import GitHubPulls
from app.github.rate_limit import RateLimits
from app.github.reviews import GitHubReviews
from app.jobs.budget import (
    BUDGET_SETTLER,
    UNSAVED_ANSWERS,
    clean_up_reservations,
    keep_storing,
    store_before_the_end,
)
from app.jobs.queue import (
    BUDGET_CLEAN_UP_JOB_NAME,
    REVIEW_JOB_NAME,
    REVIEW_QUEUE,
    REVIEW_RECOVERY_JOB_NAME,
    deserialize_job,
    redis_settings_from,
    serialize_job,
)
from app.jobs.reviews import (
    RUN_PROCESSOR,
    RUN_SWEEP,
    process_review_run,
    recover_reviews,
)
from app.jobs.worker import JOB_TIMEOUT_SECONDS, MAX_TRIES
from app.llm.client import LlmClient
from app.llm.openai_provider import build_live_provider
from app.llm.tracing import build_tracer
from app.repositories.budgets import BudgetLimits
from app.review.filters import PrLimits
from app.services.budget import UnsavedAnswers
from app.services.budget_reserve import BudgetGate
from app.services.budget_settle import BudgetSettler
from app.services.consents import ConsentService
from app.services.publisher import Publisher
from app.services.pull_reader import PullReader
from app.services.reviewer import AiReviewer
from app.services.run_processing import (
    MAX_AT_ONCE,
    RUN_TIMEOUT,
    RunProcessor,
    RunSweep,
)
from app.services.test_writing import AiTestWriter

LIVE_PROVIDER = "live_provider"
TRACER = "tracer"

# A review limits itself (``RUN_TIMEOUT``) and then writes down how it ended.
REVIEW_TIMEOUT_SECONDS = int(RUN_TIMEOUT.total_seconds()) + 60
# The reviews, and always room for the two sweeps.
MAX_PARALLEL_JOBS = MAX_AT_ONCE + 2


async def startup(ctx: dict[str, Any]) -> None:
    """Build what the jobs need, once per process. See ``worker.startup``."""
    settings: Settings = ctx["settings"]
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
    # Closing needs no price and no limit: both are in the reservation.
    # Gate and settler share ``unsaved``.
    unsaved = UnsavedAnswers()
    ctx[UNSAVED_ANSWERS] = unsaved
    settler = BudgetSettler(session_factory, unsaved=unsaved)
    ctx[BUDGET_SETTLER] = settler
    # None as long as Langfuse is not set up.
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
    )
    ctx[RUN_SWEEP] = RunSweep(session_factory)
    ctx[RUN_PROCESSOR] = (
        None
        if github_auth is None
        else RunProcessor(
            session_factory,
            auth=github_auth,
            reader=PullReader(
                GitHubPulls(limits=github_limits),
                PrLimits(
                    max_files=settings.review_max_files,
                    max_changed_lines=settings.review_max_changed_lines,
                    max_bytes=settings.review_max_diff_bytes,
                ),
            ),
            reviewer=AiReviewer(session_factory, client, settings),
            publisher=Publisher(
                session_factory,
                auth=github_auth,
                reviews=GitHubReviews(limits=github_limits),
            ),
            text_version=consent_service.current_version,
            tests=(
                AiTestWriter(session_factory, client, settings)
                if settings.review_generate_tests
                else None
            ),
        )
    )
    ctx["keep_storing"] = asyncio.create_task(keep_storing(settler))


async def shutdown(ctx: dict[str, Any]) -> None:
    storing: asyncio.Task[None] | None = ctx.get("keep_storing")
    if storing is not None:
        storing.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await storing
        # arq has cancelled and awaited the running jobs before this.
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


def build_review_worker(settings: Settings, *, burst: bool = False) -> Worker:
    """``burst=True`` stops when the queue is empty (used by the tests)."""
    return Worker(
        functions=[
            func(
                process_review_run,
                name=REVIEW_JOB_NAME,
                timeout=REVIEW_TIMEOUT_SECONDS,
                max_tries=MAX_TRIES,
                keep_result=0,
            ),
        ],
        cron_jobs=[
            cron(
                recover_reviews,
                name=REVIEW_RECOVERY_JOB_NAME,
                second=15,
                run_at_startup=True,
                timeout=JOB_TIMEOUT_SECONDS,
                max_tries=MAX_TRIES,
                keep_result=0,
            ),
            cron(
                clean_up_reservations,
                name=BUDGET_CLEAN_UP_JOB_NAME,
                # Every minute at second 45, and once when the worker starts:
                # what a crash left open is found right after the restart.
                second=45,
                run_at_startup=True,
                timeout=JOB_TIMEOUT_SECONDS,
                max_tries=MAX_TRIES,
                keep_result=0,
            ),
        ],
        queue_name=REVIEW_QUEUE,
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
    worker = build_review_worker(settings)
    # Ctrl+C on Windows, see ``worker.main``.
    with contextlib.suppress(KeyboardInterrupt):
        worker.run()


if __name__ == "__main__":
    main()
