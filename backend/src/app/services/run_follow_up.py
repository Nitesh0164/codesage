"""What has to be queued once the event of a run is committed.

The intake writes the run inside the transaction of its delivery and can call
nobody. Only after that COMMIT may a job for the run exist: an earlier one would
find nothing. So the webhook job asks here, afterwards.

Losing this step (a crash in between) means a pull request without the comment
that it was not reviewed. Rather none than two.
"""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import ReviewRunStatus
from app.repositories.context import SystemContext
from app.repositories.review_intake import run_of_delivery

FOLLOW_UP = SystemContext("run_follow_up")


class RunFollowUp:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def blocked_run(self, delivery_id: str) -> int | None:
        """The run of this delivery, if the quota blocked it."""
        async with self._sessions() as session:
            run = await run_of_delivery(session, FOLLOW_UP, delivery_id)
        if run is None or run.status is not ReviewRunStatus.QUOTA_BLOCKED:
            return None
        return run.run_id
