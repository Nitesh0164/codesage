"""Migration 0013: the usage ledger and the states of a real review run."""

from collections.abc import Sequence

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.models import LlmOutcome, LlmTask, UsageEntry
from app.models.review_run import COUNTED, ReviewRunStatus
from support.accounts import SessionFactory
from support.database import (
    downgrade_test_database,
    upgrade_test_database,
)

pytestmark = [pytest.mark.db, pytest.mark.usefixtures("db_schema")]


def entry(**changes: object) -> UsageEntry:
    values: dict[str, object] = {
        "reservation_id": None,
        "repository_id": 1,
        "review_run_id": 2,
        "provider": "fake",
        "model": "gpt-6-luna",
        "task": "review",
        "reasoning_effort": "low",
        "outcome": "answered",
        "http_status": None,
        "duration_ms": 0,
    }
    return UsageEntry(**(values | changes))


@pytest.mark.parametrize("task", list(LlmTask))
@pytest.mark.parametrize("outcome", list(LlmOutcome))
async def test_every_task_and_outcome_of_the_code_can_be_stored(
    db_session: AsyncSession, task: LlmTask, outcome: LlmOutcome
) -> None:
    status = 500 if outcome is LlmOutcome.HTTP_ERROR else None
    db_session.add(entry(task=task, outcome=outcome, http_status=status))
    await db_session.flush()


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"provider": "openai"}, "real_calls_have_a_reservation"),
        ({"provider": "other"}, "real_calls_have_a_reservation"),
        ({"reservation_id": 1}, "real_calls_have_a_reservation"),
        ({"task": "chat"}, "task_known"),
        ({"outcome": "fine"}, "outcome_known"),
        ({"outcome": "http_error"}, "http_status_when_error"),
        ({"http_status": 500}, "http_status_when_error"),
        ({"outcome": "http_error", "http_status": 99}, "http_status_when_error"),
        ({"duration_ms": -1}, "duration_not_negative"),
        ({"provider": "openai", "reservation_id": 999}, "fk_usage_ledger"),
    ],
)
async def test_what_cannot_be_true_is_refused(
    db_session: AsyncSession, changes: dict[str, object], constraint: str
) -> None:
    db_session.add(entry(**changes))
    with pytest.raises(IntegrityError, match=constraint):
        await db_session.flush()


def test_the_ledger_has_no_column_for_content() -> None:
    assert set(UsageEntry.__table__.columns.keys()) == {
        "id",
        "reservation_id",
        "repository_id",
        "review_run_id",
        "provider",
        "model",
        "task",
        "reasoning_effort",
        "outcome",
        "http_status",
        "duration_ms",
        "created_at",
    }


def test_what_was_skipped_or_blocked_does_not_count_toward_a_quota() -> None:
    assert set(ReviewRunStatus) - COUNTED == {
        ReviewRunStatus.SKIPPED_NO_CONSENT,
        ReviewRunStatus.SKIPPED_REVIEWS_OFF,
        ReviewRunStatus.QUOTA_BLOCKED,
    }


_RUN = (
    "INSERT INTO installations (github_installation_id, account_id, account_login,"
    " account_type, repository_selection, github_updated_at)"
    " VALUES (1, 1, 'a', 'User', 'all', now())",
    "INSERT INTO repositories (github_repository_id, installation_id, full_name,"
    " private, access_github_at, access_received_at)"
    " SELECT 1, id, 'a/r', true, now(), now() FROM installations",
    "INSERT INTO review_runs (repository_id, installation_id, delivery_id,"
    " pull_request_number, status, event_received_at, authorized_consent_id,"
    " authorized_switch_on_number)"
    " SELECT id, installation_id, 'd', 1, 'quota_blocked', now(), 1, 1"
    " FROM repositories",
)
_ENTRY = (
    "INSERT INTO usage_ledger (repository_id, review_run_id, provider, model, task,"
    " reasoning_effort, outcome, duration_ms)"
    " VALUES (1, 1, 'fake', 'm', 'review', 'low', 'answered', 1)",
)


@pytest.mark.parametrize("rows", [_RUN, _ENTRY], ids=["run", "entry"])
async def test_the_way_down_is_closed_while_there_is_something_to_lose(
    db_engine: AsyncEngine, committing_sessions: SessionFactory, rows: Sequence[str]
) -> None:
    async with committing_sessions() as session, session.begin():
        for row in rows:
            await session.execute(text(row))
    try:
        with pytest.raises(DBAPIError, match="0013 has to stay"):
            await downgrade_test_database(db_engine, "0012")
    finally:
        await upgrade_test_database(db_engine)


async def test_the_way_down_and_up_again(
    db_engine: AsyncEngine, committing_sessions: SessionFactory
) -> None:
    async def tables() -> list[object]:
        async with committing_sessions() as session:
            found = await session.execute(
                text("SELECT to_regclass('usage_ledger')::text")
            )
            return list(found.scalars())

    try:
        await downgrade_test_database(db_engine, "0012")
        assert await tables() == [None]
    finally:
        await upgrade_test_database(db_engine)
    assert await tables() == ["usage_ledger"]
