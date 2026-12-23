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
"""

import contextlib
from typing import Any

from arq.cron import cron
from arq.worker import Worker, func

from app.core.config import Settings, get_settings
from app.core.database import create_engine, create_session_factory
from app.core.logging import configure_logging
from app.github.token_cache import InstallationTokenCache
from app.jobs.queue import (
    RECOVERY_JOB_NAME,
    WEBHOOK_JOB_NAME,
    deserialize_job,
    redis_settings_from,
    serialize_job,
)
from app.jobs.webhooks import (
    PROCESSOR,
    process_github_webhook,
    recover_webhook_deliveries,
)
from app.services.installations import InstallationSyncService
from app.services.webhook_processing import WebhookProcessor, build_handlers

MAX_PARALLEL_JOBS = 4
# A job is cancelled after this time. Its database transaction is rolled
# back, and the delivery becomes due again by itself.
JOB_TIMEOUT_SECONDS = 60
# The queue library never repeats a job. Whether and when a delivery is
# tried again is decided by its row in PostgreSQL, not by the queue.
MAX_TRIES = 1


async def startup(ctx: dict[str, Any]) -> None:
    """Build what the jobs need, once per worker process.

    arq has already put its Redis connection into ``ctx["redis"]``. Creating
    the database engine opens no connection; the first query does.
    """
    engine = create_engine(ctx["settings"])
    ctx["db_engine"] = engine
    sync = InstallationSyncService(InstallationTokenCache(ctx["redis"]))
    ctx[PROCESSOR] = WebhookProcessor(
        create_session_factory(engine), build_handlers(sync)
    )


async def shutdown(ctx: dict[str, Any]) -> None:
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
            )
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
            )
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
