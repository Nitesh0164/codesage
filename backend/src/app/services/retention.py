"""What quotes the code of a repository is deleted after 30 days (consent text, 12.3).

The finding itself stays: where it was, how severe, and its fingerprint. Its title, its
text, the suggestion and the lines of code go. Of a generated test only its code goes,
and of a run in the sandbox what pytest said and the repaired test.

The record of an event that was not reviewed (no consent, or reviews switched off) is
deleted as a whole after 90 days. By then its delivery can no longer come again: GitHub
sends one again for 3 days, and until then two rows know it, this one and the one in
``webhook_deliveries`` (30 days).
"""

from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.repositories.budget_reserve import database_now
from app.repositories.context import SystemContext
from app.repositories.findings import purge_code
from app.repositories.generated_tests import purge_test_code
from app.repositories.sandbox_executions import purge_sandbox_texts
from app.repositories.skipped_runs import delete_skipped_runs

RETENTION = SystemContext("retention")

KEEP_CODE = timedelta(days=30)
KEEP_SKIPPED_RUNS = timedelta(days=90)
# One transaction each, so that none is long. What is left waits an hour.
SKIPPED_BATCH = 1_000
MAX_SKIPPED_BATCHES = 20


class RetentionService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def purge(self) -> int:
        """Returns from how many findings, tests and executions it was deleted."""
        async with self._sessions() as session, session.begin():
            now = await database_now(session, RETENTION)
            before = now - KEEP_CODE
            findings = await purge_code(session, RETENTION, before=before)
            tests = await purge_test_code(session, RETENTION, before=before)
            executions = await purge_sandbox_texts(session, RETENTION, before=before)
            return findings + tests + executions

    async def delete_skipped(self) -> int:
        """Returns how many runs were deleted."""
        deleted = 0
        for _ in range(MAX_SKIPPED_BATCHES):
            async with self._sessions() as session, session.begin():
                now = await database_now(session, RETENTION)
                found = await delete_skipped_runs(
                    session,
                    RETENTION,
                    created_before=now - KEEP_SKIPPED_RUNS,
                    limit=SKIPPED_BATCH,
                )
            deleted += found
            if found < SKIPPED_BATCH:
                break
        return deleted
