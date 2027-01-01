"""Deleting the record of events that were not reviewed (S6).

Only ``skipped_no_consent`` and ``skipped_reviews_off``. Such a run says that an event
came and nothing was done: no code was read, nothing was paid, and it never counted
toward a quota. It was that from its first moment and stays it, because a run only goes
forward (trigger of migration ``0014``), so nothing ever hangs on it.

Every other run is kept, whatever its age. There is no argument for the states.
"""

from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ReviewRun, ReviewRunStatus
from app.repositories.context import SystemContext

SKIPPED = (ReviewRunStatus.SKIPPED_NO_CONSENT, ReviewRunStatus.SKIPPED_REVIEWS_OFF)


async def delete_skipped_runs(
    session: AsyncSession, ctx: SystemContext, *, created_before: datetime, limit: int
) -> int:
    """Delete the oldest of them, at most ``limit``. Returns how many there were.

    Waits for nobody: what another worker is deleting is passed by.
    """
    _require(ctx)
    found = await session.execute(
        select(ReviewRun.id)
        .where(ReviewRun.status.in_(SKIPPED), ReviewRun.created_at < created_before)
        .order_by(ReviewRun.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    ids = list(found.scalars())
    if ids:
        # Locked above, so they are still what they were.
        await session.execute(
            delete(ReviewRun)
            .where(ReviewRun.id.in_(ids))
            .execution_options(synchronize_session=False)
        )
    return len(ids)


def _require(ctx: object) -> None:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
