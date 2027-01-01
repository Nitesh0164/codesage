"""What has to be queued once the event of a run is committed.

The intake writes the run inside the transaction of its delivery and can call
nobody. Only after that COMMIT may a job for the run exist: an earlier one would
find nothing. So the webhook job asks here, afterwards.

Losing this step (a crash in between) means a review that starts a minute later,
when the sweep finds it, or a pull request without the comment that it was not
reviewed. Rather none than two.
"""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.repositories.context import SystemContext
from app.repositories.review_intake import RecordedRun, run_of_delivery

FOLLOW_UP = SystemContext("run_follow_up")


class RunFollowUp:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def run_of(self, delivery_id: str) -> RecordedRun | None:
        """The run of this delivery, as it is now."""
        async with self._sessions() as session:
            return await run_of_delivery(session, FOLLOW_UP, delivery_id)
