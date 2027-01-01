"""The clean-up of budget reservations nobody closed.

A worker that crashes leaves its reservation open. Without this job the money
would stay set aside for good, and a call that may have been charged would
never be counted.

Nothing is decided here (see ``BudgetSettler.clean_up``), and no exception is
let out: the queue library would log its text.
"""

import asyncio
from typing import Any

import structlog

from app.services.budget import UnsavedAnswers
from app.services.budget_settle import BudgetSettler

log = structlog.get_logger(__name__)

# Keys in the worker's context (see review_worker.py).
BUDGET_SETTLER = "budget_settler"
UNSAVED_ANSWERS = "unsaved_answers"


STORE_AGAIN_SECONDS = 30.0
# One try that hangs must not be the last one.
ONE_TRY_SECONDS = 60.0
# Shorter than the ten seconds Docker gives a container to stop.
LAST_TRY_SECONDS = 5.0


async def keep_storing(
    settler: BudgetSettler,
    *,
    pause: float = STORE_AGAIN_SECONDS,
    seconds: float = ONE_TRY_SECONDS,
) -> None:
    """Runs as long as the worker: stores the answers THIS process has kept.

    No job of the queue: with several workers a job goes to any of them, and
    the memory of this one is known to this one only. With nothing kept it
    does not touch the database.
    """
    while True:
        await asyncio.sleep(pause)
        try:
            # Not wait_for: in Python 3.11 it can swallow the cancellation that
            # ends this loop, and the worker would never stop.
            async with asyncio.timeout(seconds):
                await settler.store_unsaved()
        except TimeoutError:
            # Cancelled, so the answer is kept.
            log.error("budget_storing_timed_out")


async def store_before_the_end(
    settler: BudgetSettler,
    unsaved: UnsavedAnswers,
    *,
    seconds: float = LAST_TRY_SECONDS,
) -> None:
    """The worker stops (every deployment does that), and its memory is gone."""
    try:
        async with asyncio.timeout(seconds):
            await settler.store_unsaved()
    except TimeoutError:
        log.error("budget_last_try_timed_out")
    for reservation_id, _ in unsaved.all():
        # Its tokens are in the line "budget_answer_kept".
        log.error("budget_answer_lost", reservation_id=reservation_id)


async def clean_up_reservations(ctx: dict[str, Any]) -> str:
    """Release what was never sent, charge in full what may have been."""
    settler: BudgetSettler = ctx[BUDGET_SETTLER]
    problem: str | None = None
    try:
        report = await settler.clean_up()
        return (
            f"released={report.released} charged_in_full={report.charged_in_full} "
            f"failed={report.failed}"
        )
    except Exception as exc:
        # The database is unreachable, most likely. Everything stays open and
        # the next run finds it.
        problem = type(exc).__name__
    log.error("budget_clean_up_error", error_type=problem)
    return "error"
