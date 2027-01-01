"""The worker process: ``python -m app.jobs.worker`` (``uv run poe worker``).

It waits on the Redis queue and runs jobs. It is a separate process from the
API on purpose: a slow or crashing job never delays a webhook answer, and
either side can be restarted alone.

Redis only carries pointers ("look at delivery X"). What has to be done, and
whether it was done, is recorded in PostgreSQL. The worker therefore also
runs a sweep, when it starts and then once a minute, that queues every
delivery PostgreSQL says is due. A restarted worker, a restarted Redis or a
job that never reached the queue all end the same way: the sweep finds the
delivery and it is processed.

The access sync works the same way: which user is due is written in
PostgreSQL, and a dispatcher job queues the due users once a minute.
"""

import asyncio
import contextlib
from datetime import timedelta
from typing import Any

from arq.cron import cron
from arq.worker import Worker, func

from app.core.config import Settings, get_settings
from app.core.database import create_engine, create_session_factory
from app.core.logging import configure_logging
from app.github.app_auth import build_github_app_auth
from app.github.comments import GitHubComments
from app.github.token_cache import InstallationTokenCache
from app.jobs.access import ACCESS_SYNC, dispatch_access_syncs, sync_user_access
from app.jobs.budget import (
    BUDGET_SETTLER,
    UNSAVED_ANSWERS,
    clean_up_reservations,
    keep_storing,
    store_before_the_end,
)
from app.jobs.queue import (
    ACCESS_DISPATCH_JOB_NAME,
    ACCESS_SYNC_JOB_NAME,
    BUDGET_CLEAN_UP_JOB_NAME,
    QUOTA_NOTICE_JOB_NAME,
    RECOVERY_JOB_NAME,
    SESSION_PURGE_JOB_NAME,
    WEBHOOK_JOB_NAME,
    deserialize_job,
    redis_settings_from,
    serialize_job,
)
from app.jobs.quota_notice import QUOTA_NOTICE, post_quota_notice
from app.jobs.sessions import SESSIONS, purge_ended_sessions
from app.jobs.webhooks import (
    PROCESSOR,
    RUN_FOLLOW_UP,
    process_github_webhook,
    recover_webhook_deliveries,
)
from app.services.access_sync import build_access_sync
from app.services.budget import UnsavedAnswers
from app.services.budget_settle import BudgetSettler
from app.services.consents import ConsentService
from app.services.installations import InstallationSyncService
from app.services.pull_requests import PullRequestIntake
from app.services.quota_notice import QuotaNotice
from app.services.review_quota import QuotaDefaults
from app.services.run_follow_up import RunFollowUp
from app.services.sessions import SessionService
from app.services.webhook_processing import WebhookProcessor, build_handlers

MAX_PARALLEL_JOBS = 4
# A job is cancelled after this time. Its database transaction is rolled
# back, and the delivery becomes due again by itself.
JOB_TIMEOUT_SECONDS = 60
# The queue library never repeats a job. Whether and when a delivery is
# tried again is decided by its row in PostgreSQL, not by the queue.
MAX_TRIES = 1
# One access sync may talk to GitHub for up to 90 seconds
# (``access_sync.MAX_SECONDS_PER_SYNC``), after one possible token refresh.
# The job gets more time than that, so it is never cut off in the middle.
ACCESS_SYNC_TIMEOUT_SECONDS = 150


async def startup(ctx: dict[str, Any]) -> None:
    """Build what the jobs need, once per worker process.

    arq has already put its Redis connection into ``ctx["redis"]``. Creating
    the database engine opens no connection; the first query does.
    """
    settings: Settings = ctx["settings"]
    # Through the same service as the API: a CONSENT_TEXT_VERSION nobody
    # registered stops the worker here, before it opens or processes
    # anything. The version is all the pull request intake is given.
    consent_service = ConsentService(text_version=settings.consent_text_version)
    quota = QuotaDefaults(
        reviews_per_day=settings.quota_reviews_per_day,
        reviews_per_month=settings.quota_reviews_per_month,
    )
    pull_requests = PullRequestIntake(
        text_version=consent_service.current_version, quota=quota
    )
    # A missing or invalid private key stops the worker here, like the API.
    # None if the GitHub App is not configured.
    github_auth = build_github_app_auth(settings, ctx["redis"])
    engine = create_engine(settings)
    ctx["db_engine"] = engine
    session_factory = create_session_factory(engine)
    sync = InstallationSyncService(InstallationTokenCache(ctx["redis"]))
    ctx[PROCESSOR] = WebhookProcessor(
        session_factory, build_handlers(sync, pull_requests)
    )
    ctx[RUN_FOLLOW_UP] = RunFollowUp(session_factory)
    ctx[QUOTA_NOTICE] = (
        None
        if github_auth is None
        else QuotaNotice(
            session_factory,
            auth=github_auth,
            comments=GitHubComments(),
            defaults=quota,
            text_version=consent_service.current_version,
        )
    )
    ctx[SESSIONS] = SessionService(
        session_factory, idle=timedelta(hours=settings.session_idle_hours)
    )
    # Closing needs no price and no limit: both are in the reservation.
    # The gate of 4.3 has to get the same ``unsaved``.
    unsaved = UnsavedAnswers()
    ctx[UNSAVED_ANSWERS] = unsaved
    settler = BudgetSettler(session_factory, unsaved=unsaved)
    ctx[BUDGET_SETTLER] = settler
    ctx["keep_storing"] = asyncio.create_task(keep_storing(settler))
    # None unless sign-in is configured (client id, client secret and an
    # encryption key). Without it there are no stored tokens to sync with.
    ctx[ACCESS_SYNC] = build_access_sync(settings, session_factory)


async def shutdown(ctx: dict[str, Any]) -> None:
    storing: asyncio.Task[None] | None = ctx.get("keep_storing")
    if storing is not None:
        storing.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await storing
        # arq has cancelled and awaited the running jobs before this.
        await store_before_the_end(ctx[BUDGET_SETTLER], ctx[UNSAVED_ANSWERS])
    engine = ctx.get("db_engine")
    if engine is not None:
        await engine.dispose()


def build_worker(settings: Settings, *, burst: bool = False) -> Worker:
    """``burst=True`` stops when the queue is empty (used by the tests)."""
    return Worker(
        functions=[
            func(
                process_github_webhook,
                name=WEBHOOK_JOB_NAME,
                timeout=JOB_TIMEOUT_SECONDS,
                max_tries=MAX_TRIES,
                # Results are not kept: nothing reads them, and the less
                # that stays in Redis the better.
                keep_result=0,
            ),
            func(
                sync_user_access,
                name=ACCESS_SYNC_JOB_NAME,
                timeout=ACCESS_SYNC_TIMEOUT_SECONDS,
                max_tries=MAX_TRIES,
                keep_result=0,
            ),
            func(
                post_quota_notice,
                name=QUOTA_NOTICE_JOB_NAME,
                # Two calls to GitHub of at most 10 seconds each.
                timeout=JOB_TIMEOUT_SECONDS,
                max_tries=MAX_TRIES,
                keep_result=0,
            ),
        ],
        cron_jobs=[
            cron(
                recover_webhook_deliveries,
                name=RECOVERY_JOB_NAME,
                # Every minute at second 0, and once when the worker starts.
                # unique (the default): with several workers, one runs it.
                second=0,
                run_at_startup=True,
                timeout=JOB_TIMEOUT_SECONDS,
                max_tries=MAX_TRIES,
                keep_result=0,
            ),
            cron(
                dispatch_access_syncs,
                name=ACCESS_DISPATCH_JOB_NAME,
                # Every minute at second 30 (half a minute apart from the
                # delivery sweep), and once when the worker starts.
                second=30,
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
            cron(
                purge_ended_sessions,
                name=SESSION_PURGE_JOB_NAME,
                # Once an hour, at minute 7. Not at start: nothing depends
                # on it, and a restarted worker has more urgent work.
                minute=7,
                second=0,
                timeout=JOB_TIMEOUT_SECONDS,
                max_tries=MAX_TRIES,
                keep_result=0,
            ),
        ],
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
    worker = build_worker(settings)
    # Ctrl+C on Windows, where arq cannot install signal handlers, arrives
    # as KeyboardInterrupt. It is a normal way to stop, not an error.
    with contextlib.suppress(KeyboardInterrupt):
        worker.run()


if __name__ == "__main__":
    main()
