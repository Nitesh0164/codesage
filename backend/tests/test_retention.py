"""What quotes the code of a repository is gone after 30 days."""

from typing import Any

import pytest
from sqlalchemy import text
from structlog.testing import capture_logs

from app.jobs.retention import RETENTION_SERVICE, purge_stored_code
from app.repositories.findings import NewFinding, add_findings
from app.review.findings import Category, Finding, Severity, Source
from app.services.retention import RetentionService
from support.accounts import SessionFactory
from support.runs import TEST, run_scene


@pytest.mark.db
async def test_code_is_deleted_after_30_days_and_the_finding_stays(
    session_factory: SessionFactory,
) -> None:
    runs = await run_scene(session_factory)
    run_id = await runs.run()
    await runs.sql(
        "UPDATE review_runs SET status = 'running', started_at = now() WHERE id = :id",
        id=run_id,
    )
    finding = Finding(
        path="app/one.py",
        line=1,
        end_line=1,
        severity=Severity.LOW,
        category=Category.BUG,
        source=Source.MODEL,
        confidence=0.9,
        title="T",
        message="M",
        suggestion="S",
    )
    async with session_factory() as session, session.begin():
        new = [NewFinding(finding, f"{n:064x}", "x = 1") for n in range(2)]
        await add_findings(session, TEST, run_id, new)
    await runs.sql(
        "UPDATE findings SET created_at = now() - interval '30 days 1 minute' "
        "WHERE fingerprint = :old",
        old=f"{0:064x}",
    )
    ctx = {RETENTION_SERVICE: RetentionService(session_factory)}

    with capture_logs() as logs:
        assert await purge_stored_code(ctx) == "purged=1"
        assert await purge_stored_code(ctx) == "purged=0"

    async with session_factory() as session:
        found = await session.execute(text("SELECT * FROM findings ORDER BY id"))
        old, recent = found.all()
    assert (old.title, old.message, old.suggestion, old.snippet) == (None,) * 4
    assert (old.path, old.line, old.severity) == ("app/one.py", 1, "low")
    assert (recent.title, recent.snippet) == ("T", "x = 1")
    assert [line["event"] for line in logs] == ["stored_code_purged"]


async def test_a_database_that_is_down_is_told_by_its_kind_only() -> None:
    class Down:
        async def purge(self) -> int:
            raise OSError("leak-marker")

        async def delete_skipped(self) -> int:
            return 0

    ctx: dict[str, Any] = {RETENTION_SERVICE: Down()}
    with capture_logs() as logs:
        assert await purge_stored_code(ctx) == "error"
    assert [line["error_type"] for line in logs] == ["OSError"]
    assert "leak-marker" not in str(logs)
