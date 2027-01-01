"""Puts jobs into the Redis queue that the worker reads (arq).

arq stores a job as one Redis value and its id in a sorted set. By default
it serialises jobs with pickle. Unpickling runs code chosen by whoever wrote
the bytes, so anyone able to write to Redis could run code in the worker.
CodeSage uses JSON instead: data only.
"""

import json
from typing import Any

from arq.connections import ArqRedis, RedisSettings

from app.core.config import Settings

WEBHOOK_JOB_NAME = "process_github_webhook"
RECOVERY_JOB_NAME = "recover_webhook_deliveries"
SESSION_PURGE_JOB_NAME = "purge_ended_sessions"
CODE_PURGE_JOB_NAME = "purge_stored_code"
ACCESS_SYNC_JOB_NAME = "sync_user_access"
ACCESS_DISPATCH_JOB_NAME = "dispatch_access_syncs"
QUOTA_NOTICE_JOB_NAME = "post_quota_notice"
BUDGET_CLEAN_UP_JOB_NAME = "clean_up_reservations"
REVIEW_JOB_NAME = "process_review_run"
REVIEW_RECOVERY_JOB_NAME = "recover_reviews"
SANDBOX_JOB_NAME = "run_generated_tests"
SANDBOX_RECOVERY_JOB_NAME = "recover_sandbox"

# Reviews wait in a queue of their own, for a worker of their own. One takes
# minutes, and webhooks must not wait for it. (arq also blocks the id of a job
# whose worker was killed for as long as the LONGEST job may take.)
REVIEW_QUEUE = "codesage:reviews"
# And the sandbox: only its worker may use Docker.
SANDBOX_QUEUE = "codesage:sandbox"

_SOCKET_TIMEOUT_SECONDS = 2.0


def serialize_job(data: dict[str, Any]) -> bytes:
    return json.dumps(data, separators=(",", ":")).encode("utf-8")


def deserialize_job(raw: bytes) -> dict[str, Any]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("a job must be a JSON object")
    return data


def redis_settings_from(settings: Settings) -> RedisSettings:
    """arq's own connection settings, built from ours (for the worker)."""
    return RedisSettings(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password.get_secret_value(),
    )


class JobQueue:
    def __init__(self, arq_redis: ArqRedis) -> None:
        self._redis = arq_redis

    async def enqueue_webhook(self, delivery_id: str) -> bool:
        """Queue one delivery. False if a job for it is already waiting.

        The job is a pointer and nothing more: everything about the
        delivery lives in PostgreSQL. Losing the queue loses no delivery.
        """
        job = await self._redis.enqueue_job(
            WEBHOOK_JOB_NAME,
            delivery_id,
            # arq refuses a second job with the same id while the first one
            # is still queued or running.
            _job_id=f"github-delivery:{delivery_id}",
        )
        return job is not None

    async def enqueue_access_sync(self, user_id: int) -> bool:
        """Queue the access sync of one user. False if one is already
        waiting or running: there is never more than one job per user.

        Like a delivery job this is only a pointer. Whether a user is due
        is recorded in PostgreSQL, and the worker's dispatcher queues every
        due user once a minute, so a lost job is only a short delay.
        """
        job = await self._redis.enqueue_job(
            ACCESS_SYNC_JOB_NAME, user_id, _job_id=f"access-sync:{user_id}"
        )
        return job is not None

    async def enqueue_quota_notice(self, run_id: int) -> bool:
        """Queue the comment about one blocked run. Whether it is posted is
        decided by the job; twice in the queue is still one comment."""
        job = await self._redis.enqueue_job(
            QUOTA_NOTICE_JOB_NAME, run_id, _job_id=f"quota-notice:{run_id}"
        )
        return job is not None

    async def enqueue_review_run(self, run_id: int) -> bool:
        """Queue one review. A pointer, like a delivery: the worker's sweep queues
        every waiting run again, once a minute."""
        job = await self._redis.enqueue_job(
            REVIEW_JOB_NAME,
            run_id,
            _job_id=f"review-run:{run_id}",
            _queue_name=REVIEW_QUEUE,
        )
        return job is not None

    async def enqueue_sandbox_run(self, run_id: int) -> bool:
        """Queue the generated tests of one run. A pointer: what waits is found in
        PostgreSQL once a minute, and the job asks whether it may."""
        job = await self._redis.enqueue_job(
            SANDBOX_JOB_NAME,
            run_id,
            _job_id=f"sandbox-run:{run_id}",
            _queue_name=SANDBOX_QUEUE,
        )
        return job is not None

    async def aclose(self) -> None:
        await self._redis.aclose()


def create_job_queue(settings: Settings) -> JobQueue:
    """Creating the queue opens no connection; the first enqueue does."""
    return JobQueue(
        ArqRedis(
            host=settings.redis_host,
            port=settings.redis_port,
            password=settings.redis_password.get_secret_value(),
            socket_connect_timeout=_SOCKET_TIMEOUT_SECONDS,
            socket_timeout=_SOCKET_TIMEOUT_SECONDS,
            job_serializer=serialize_job,
            job_deserializer=deserialize_job,
        )
    )
