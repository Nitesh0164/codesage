"""What quotes the code of a repository is deleted after 30 days (consent text, 12.3).

The finding itself stays: where it was, how severe, and its fingerprint. Its title, its
text, the suggestion and the lines of code go. Of a generated test only its code goes.
"""

from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.repositories.budget_reserve import database_now
from app.repositories.context import SystemContext
from app.repositories.findings import purge_code
from app.repositories.generated_tests import purge_test_code

RETENTION = SystemContext("retention")

KEEP_CODE = timedelta(days=30)


class RetentionService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def purge(self) -> int:
        """Returns from how many findings and tests the code was deleted."""
        async with self._sessions() as session, session.begin():
            now = await database_now(session, RETENTION)
            before = now - KEEP_CODE
            findings = await purge_code(session, RETENTION, before=before)
            tests = await purge_test_code(session, RETENTION, before=before)
            return findings + tests
