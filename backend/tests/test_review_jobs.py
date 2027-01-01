"""The two jobs around ``RunProcessor`` and ``RunSweep``."""

from typing import Any

import pytest
from structlog.testing import capture_logs

from app.jobs.queue import REVIEW_QUEUE
from app.jobs.reviews import (
    RUN_PROCESSOR,
    RUN_SWEEP,
    process_review_run,
    recover_reviews,
)
from app.services.run_processing import BUSY, COMPLETED

LEAK = "leak-marker-77aa"


class Redis:
    def __init__(self) -> None:
        self.jobs: list[tuple[str, int, str]] = []
        self.fails = False

    async def enqueue_job(
        self, name: str, run_id: int, *, _job_id: str, _queue_name: str
    ) -> object:
        assert _queue_name == REVIEW_QUEUE
        if self.fails:
            raise ConnectionError(LEAK)
        self.jobs.append((name, run_id, _job_id))
        return object()


class Service:
    def __init__(self, answer: Any) -> None:
        self.answer = answer

    async def process(self, _: int) -> Any:
        return self._answer()

    async def sweep(self) -> Any:
        return self._answer()

    async def waiting(self) -> Any:
        return self._answer()

    def _answer(self) -> Any:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _ctx(processor: Any = COMPLETED, waiting: Any = (4, 5)) -> dict[str, Any]:
    return {
        "redis": Redis(),
        RUN_PROCESSOR: None if processor is None else Service(processor),
        RUN_SWEEP: Service(waiting if isinstance(waiting, Exception) else [*waiting]),
    }


def _queued(ctx: dict[str, Any]) -> list[tuple[str, int, str]]:
    return list(ctx["redis"].jobs)


NEXT = [
    ("process_review_run", 4, "review-run:4"),
    ("process_review_run", 5, "review-run:5"),
]


@pytest.mark.parametrize("bad", [None, "1", True, 0, -1, 2**63, 1.0])
async def test_arguments_that_are_not_ours(bad: Any) -> None:
    ctx = _ctx()
    assert await process_review_run(ctx, bad) == "invalid"
    assert _queued(ctx) == []


async def test_after_a_run_the_next_ones_are_queued() -> None:
    ctx = _ctx()
    assert await process_review_run(ctx, 1) == COMPLETED
    assert _queued(ctx) == NEXT


async def test_without_room_nothing_is_queued() -> None:
    """Otherwise a waiting run would be queued and refused without an end."""
    ctx = _ctx(BUSY)
    assert await process_review_run(ctx, 1) == BUSY
    assert _queued(ctx) == []


async def test_without_the_github_app_nothing_is_done() -> None:
    ctx = _ctx(None)
    assert await process_review_run(ctx, 1) == "not_configured"
    assert await recover_reviews(ctx) == "waiting=2 queued=0"
    assert _queued(ctx) == []


async def test_the_sweep_queues_what_waits() -> None:
    ctx = _ctx()
    assert await recover_reviews(ctx) == "waiting=2 queued=2"
    assert _queued(ctx) == NEXT


async def test_no_error_gets_out_or_into_the_log() -> None:
    down = ConnectionError(LEAK)
    with capture_logs() as logs:
        assert await process_review_run(_ctx(down), 1) == "error"
        assert await process_review_run(_ctx(waiting=down), 1) == COMPLETED
        ctx = _ctx()
        ctx["redis"].fails = True
        assert await process_review_run(ctx, 1) == COMPLETED
        assert await recover_reviews(ctx) == "error"
        assert await recover_reviews(_ctx(waiting=down)) == "error"
    assert LEAK not in str(logs)
    assert [line["event"] for line in logs] == [
        "review_job_error",
        "review_queue_error",
        "review_queue_error",
        "review_recovery_error",
        "review_recovery_error",
    ]
