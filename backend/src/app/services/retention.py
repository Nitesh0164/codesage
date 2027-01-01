"""What quotes the code of a repository is deleted after 30 days (consent text, 12.3).

The finding itself stays: where it was, how severe, and its fingerprint. Its title, its
text, the suggestion and the lines of code go.
"""

from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.repositories.budget_reserve import database_now
from app.repositories.context import SystemContext
from app.repositories.findings import purge_code

RETENTION = SystemContext("retention")

KEEP_CODE = timedelta(days=30)


class RetentionService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def purge(self) -> int:
        """Returns from how many findings the code was deleted."""
        async with self._sessions() as session, session.begin():
            now = await database_now(session, RETENTION)
            return await purge_code(session, RETENTION, before=now - KEEP_CODE)
