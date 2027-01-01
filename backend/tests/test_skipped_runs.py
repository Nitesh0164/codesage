"""The record of events that were not reviewed is deleted after 90 days, and no other
run is (S6)."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text
from structlog.testing import capture_logs

from app.jobs.retention import RETENTION_SERVICE, purge_stored_code
from app.models import Base, ReviewRunStatus
from app.models.review_run import COUNTED
from app.repositories.review_intake import accepted_reviews
from app.repositories.review_runs import record_skipped_run
from app.repositories.skipped_runs import SKIPPED, delete_skipped_runs
from app.services import retention
from app.services.retention import KEEP_SKIPPED_RUNS, RetentionService
from app.services.webhook_deliveries import RETENTION as KEEP_DELIVERIES
from support.accounts import SessionFactory
from support.runs import TEST, RunScene, run_scene

NO_CONSENT, SWITCHED_OFF = SKIPPED
OLD = "90 days 1 minute"
RECENT = "89 days 23 hours"
# What a run has to have in its state, by the rules of the table.
ENDS = {
    "running": "started_at = now()",
    "completed": "started_at = now(), finished_at = now()",
    "failed": "finished_at = now(), end_reason = 'interrupted'",
    "not_reviewed": "finished_at = now(), end_reason = 'pull_request_closed'",
    "superseded": "finished_at = now()",
}


class Scene:
    def __init__(self, runs: RunScene, factory: SessionFactory) -> None:
        self.runs = runs
        self.factory = factory
        self.service = RetentionService(factory)
        self._deliveries = 0

    async def skip(
        self, status: ReviewRunStatus, age: str = OLD, *, delivery: str | None = None
    ) -> bool:
        """An event that is not reviewed, recorded by the real code."""
        self._deliveries += 1
        name = delivery or f"skipped-{self._deliveries}"
        async with self.factory() as session, session.begin():
            installation = await session.execute(
                text("SELECT installation_id FROM repositories WHERE id = :id"),
                {"id": self.runs.t.repo_a},
            )
            written = await record_skipped_run(
                session,
                TEST,
                repository_id=self.runs.t.repo_a,
                installation_id=installation.scalar_one(),
                delivery_id=name,
                pull_request_number=7,
                status=status,
                event_received_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        await self.age(age, name)
        return written

    async def age(self, age: str, delivery: str) -> None:
        await self.runs.sql(
            "UPDATE review_runs SET created_at = now() - CAST(:age AS text)::interval "
            "WHERE delivery_id = :delivery",
            age=age,
            delivery=delivery,
        )

    async def reviewed(self, status: str, number: int) -> int:
        """A run that is not skipped, as old as the others."""
        run_id = await self.runs.run(number=number)
        if status == "quota_blocked":
            # It starts like this. No run becomes one.
            await self.runs.sql("ALTER TABLE review_runs DISABLE TRIGGER USER")
            await self._set(run_id, "status = 'quota_blocked'")
            await self.runs.sql("ALTER TABLE review_runs ENABLE TRIGGER USER")
        elif status != "queued":
            if status == "completed":
                await self._set(run_id, f"status = 'running', {ENDS['running']}")
            await self._set(run_id, f"status = '{status}', {ENDS[status]}")
        await self._set(run_id, "created_at = now() - interval '400 days'")
        return run_id

    async def _set(self, run_id: int, what: str) -> None:
        # Only the fixed words of this file.
        await self.runs.sql(
            f"UPDATE review_runs SET {what} WHERE id = :id",  # noqa: S608
            id=run_id,
        )

    async def statuses(self) -> list[str]:
        async with self.factory() as session:
            found = await session.execute(
                text("SELECT status FROM review_runs ORDER BY id")
            )
            return list(found.scalars())

    async def count(self) -> int:
        return len(await self.statuses())


@pytest.fixture
async def s(session_factory: SessionFactory) -> Scene:
    return Scene(await run_scene(session_factory), session_factory)


@pytest.fixture
async def live(committing_sessions: SessionFactory) -> Scene:
    return Scene(await run_scene(committing_sessions), committing_sessions)


def test_which_runs_these_are() -> None:
    assert {status.value for status in SKIPPED} == {
        "skipped_no_consent",
        "skipped_reviews_off",
    }
    # None of them counts toward a quota: deleting one gives nothing back.
    assert not COUNTED & set(SKIPPED)


def test_a_delivery_cannot_come_again_by_then() -> None:
    """While its delivery is on record, that row is enough. After that GitHub has long
    stopped: it sends one again for 3 days."""
    assert timedelta(days=90) == KEEP_SKIPPED_RUNS
    assert KEEP_SKIPPED_RUNS > KEEP_DELIVERIES > timedelta(days=3)


@pytest.mark.db
@pytest.mark.parametrize("status", SKIPPED)
async def test_a_skipped_run_is_deleted_after_90_days(
    s: Scene, status: ReviewRunStatus
) -> None:
    await s.skip(status, OLD)
    await s.skip(status, RECENT)
    with capture_logs() as logs:
        assert await purge_stored_code({RETENTION_SERVICE: s.service}) == "purged=0"
    assert await s.count() == 1
    assert [line for line in logs if line["event"] == "skipped_runs_deleted"] == [
        {"event": "skipped_runs_deleted", "log_level": "info", "runs": 1}
    ]
    # And that is all.
    assert await s.service.delete_skipped() == 0


@pytest.mark.db
async def test_no_other_run_is_deleted_however_old(s: Scene) -> None:
    others = sorted({status.value for status in ReviewRunStatus} - set(SKIPPED))
    assert len(others) == 7
    for number, status in enumerate(others, start=1):
        await s.reviewed(status, number)
    await s.skip(NO_CONSENT)
    assert await s.service.delete_skipped() == 1
    assert sorted(await s.statuses()) == others


@pytest.mark.db
async def test_only_the_age_of_the_row_counts(s: Scene) -> None:
    """Not when the event was received: that is an old date in every row here."""
    await s.skip(NO_CONSENT, "0 days")
    assert await s.service.delete_skipped() == 0


@pytest.mark.db
async def test_the_quota_is_the_same_before_and_after(s: Scene) -> None:
    await s.runs.run()
    await s.skip(NO_CONSENT)
    await s.skip(SWITCHED_OFF)

    async def used() -> Any:
        async with s.factory() as session:
            account = await session.execute(
                text(
                    "SELECT i.account_id FROM installations i JOIN repositories r "
                    "ON r.installation_id = i.id WHERE r.id = :id"
                ),
                {"id": s.runs.t.repo_a},
            )
            now = (await session.execute(select(func.now()))).scalar_one()
            found = await session.execute(accepted_reviews(account.scalar_one(), now))
            return tuple(found.one())

    before = await used()
    assert before == (1, 1)
    assert await s.service.delete_skipped() == 2
    assert await used() == before


@pytest.mark.db
async def test_while_the_run_is_there_its_delivery_is_known(s: Scene) -> None:
    await s.skip(NO_CONSENT, RECENT, delivery="the-delivery")
    await s.service.delete_skipped()
    assert not await s.skip(NO_CONSENT, RECENT, delivery="the-delivery")
    assert await s.count() == 1


@pytest.mark.db
async def test_it_goes_in_batches_and_stops(
    s: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retention, "SKIPPED_BATCH", 2)
    monkeypatch.setattr(retention, "MAX_SKIPPED_BATCHES", 2)
    for _ in range(5):
        await s.skip(NO_CONSENT)
    assert await s.service.delete_skipped() == 4
    assert await s.service.delete_skipped() == 1
    assert await s.count() == 0


@pytest.mark.db
async def test_two_workers_take_different_rows_and_nobody_waits(live: Scene) -> None:
    for _ in range(4):
        await live.skip(NO_CONSENT)
    before = datetime.now(UTC) - KEEP_SKIPPED_RUNS
    async with live.factory() as first, first.begin():
        taken = await delete_skipped_runs(first, TEST, created_before=before, limit=3)
        async with live.factory() as second, second.begin():
            await second.execute(text("SET LOCAL lock_timeout = '2s'"))
            rest = await delete_skipped_runs(
                second, TEST, created_before=before, limit=3
            )
    assert (taken, rest) == (3, 1)
    assert await live.count() == 0


@pytest.mark.db
async def test_nothing_can_hang_on_such_a_run(s: Scene) -> None:
    """Every table that knows runs, by its columns. What goes with a run (CASCADE)
    needs one that was started; the money is on record without a foreign key."""
    await s.skip(NO_CONSENT)
    with_runs = {
        name: bool(table.c.review_run_id.foreign_keys)
        for name, table in Base.metadata.tables.items()
        if "review_run_id" in table.c
    }
    assert with_runs == {
        "budget_reservations": False,
        "usage_ledger": False,
        "findings": True,
        "generated_tests": True,
        "sandbox_executions": True,
        "tool_calls": True,
    }
    # A skipped run never becomes another one: the rule this rests on.
    with pytest.raises(Exception, match="a run only goes forward"):
        await s.runs.sql("UPDATE review_runs SET status = 'queued'")


@pytest.mark.db
async def test_only_the_system_deletes(s: Scene) -> None:
    wrong: Any = None
    async with s.factory() as session:
        with pytest.raises(TypeError, match="a SystemContext is required"):
            await delete_skipped_runs(
                session, wrong, created_before=datetime.now(UTC), limit=1
            )


@pytest.mark.parametrize("broken", ["purge", "delete_skipped"])
async def test_one_deletion_that_fails_does_not_stop_the_other(broken: str) -> None:
    done: list[str] = []

    class Service:
        async def purge(self) -> int:
            return await self._do("purge")

        async def delete_skipped(self) -> int:
            return await self._do("delete_skipped")

        async def _do(self, name: str) -> int:
            done.append(name)
            if name == broken:
                raise OSError("leak-marker")
            return 1

    ctx: dict[str, Any] = {RETENTION_SERVICE: Service()}
    with capture_logs() as logs:
        answer = await purge_stored_code(ctx)
    assert answer == ("error" if broken == "purge" else "purged=1")
    assert done == ["purge", "delete_skipped"]
    assert [line["error_type"] for line in logs if "error_type" in line] == ["OSError"]
    assert "leak-marker" not in str(logs)
