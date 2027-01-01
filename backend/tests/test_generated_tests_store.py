"""The tests the model wrote: storing, showing, purging (migration 0016).

On PostgreSQL, in the world of ``support.authz.two_tenants``:

    installation 4242: repositories 701, 702     installation 5151: 703
    ALICE: 701 admin, 702 read                   BOB: 703 write
"""

import asyncio
import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.permissions import Permission
from app.core.errors import NotFoundError
from app.models import NoTestReason, RunEnd, StoredTest
from app.models.generated_test import MAX_TEST_CODE
from app.repositories import generated_tests as store
from app.repositories.context import UserContext
from app.repositories.findings import InvalidRecordError, Stored
from app.repositories.generated_tests import MAX_TESTS, NewTest
from app.repositories.run_processing import end_run, start_run
from app.services.retention import RetentionService
from app.services.sessions import SignedInUser
from app.testgen.generate import NoTest
from app.testgen.targets import MAX_TARGETS
from support.accounts import SessionFactory
from support.database import (
    APP_TABLES,
    downgrade_test_database,
    upgrade_test_database,
)
from support.installations import (
    OTHER_INSTALLATION_ID,
    REPO_A,
    REPO_B,
    REPO_C,
    at,
    envelope,
    repositories_payload,
)
from support.runs import TEST, RunScene, run_scene

NOW = datetime(2026, 1, 1, tzinfo=UTC)
LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)
MARK = "CODE-MARKER-91ab"
CODE = f"def test_f():\n    assert f(1) == 2  # {MARK}\n"
NEW = NewTest("src/app.py", "Shop.buy", 3, 1, code=CODE)
NONE = NewTest("src/app.py", "sell", 9, 0, reason=NoTestReason.NO_ROOM)


@pytest.fixture
async def s(session_factory: SessionFactory) -> RunScene:
    return await run_scene(session_factory)


@pytest.fixture
async def live(committing_sessions: SessionFactory) -> RunScene:
    return await run_scene(committing_sessions)


async def running(s: RunScene, **changes: Any) -> int:
    run_id = await s.run(**changes)
    async with s.t.world.factory() as session, session.begin():
        assert await start_run(session, TEST, run_id, accepted_since=LONG_AGO, now=NOW)
    return run_id


async def end(s: RunScene, run_id: int, how: RunEnd | None = None) -> None:
    async with s.t.world.factory() as session, session.begin():
        assert await end_run(session, TEST, run_id, how, now=NOW)


async def add(s: RunScene, run_id: int, *new: NewTest) -> Stored:
    async with s.t.world.factory() as session, session.begin():
        return await store.add_tests(session, TEST, run_id, new)


async def rows(s: RunScene) -> list[Any]:
    async with s.t.world.factory() as session:
        found = await session.execute(text("SELECT * FROM generated_tests ORDER BY id"))
        return list(found.all())


async def shown(
    s: RunScene, user: SignedInUser, run_id: int, repository_id: int | None = None
) -> list[StoredTest]:
    async with s.t.world.factory() as session, session.begin():
        grant = await s.t.world.authorizer().require_repo_access(
            session, user, repository_id or s.t.repo_a, Permission.READ
        )
        return await store.list_tests(session, grant, run_id)


# --- Storing --------------------------------------------------------------------------


async def test_a_test_and_a_reason_are_stored_and_shown_in_order(s: RunScene) -> None:
    run_id = await running(s)

    assert await add(s, run_id, NEW, NONE) is Stored.STORED

    first, second = await shown(s, s.t.alice, run_id)
    assert (first.review_run_id, first.path, first.name) == (
        run_id,
        "src/app.py",
        "Shop.buy",
    )
    assert (first.line, first.attempts) == (3, 1)
    assert (first.status, first.reason, first.code) == ("generated", None, CODE)
    assert first.code_sha256 == hashlib.sha256(CODE.encode()).hexdigest()
    assert first.code_purged_at is None
    assert (second.name, second.line, second.attempts) == ("sell", 9, 0)
    assert (second.status, second.reason) == ("not_generated", "no_room")
    assert (second.code, second.code_sha256) == (None, None)
    assert MARK not in repr((NEW, first))


async def test_a_run_gets_its_tests_once(s: RunScene) -> None:
    run_id = await running(s)
    assert await add(s, run_id) is Stored.STORED
    assert await rows(s) == []
    assert await add(s, run_id, NEW) is Stored.STORED
    assert await add(s, run_id, NONE) is Stored.ALREADY_THERE
    assert [row.name for row in await rows(s)] == ["Shop.buy"]


@pytest.mark.parametrize("state", ["queued", "completed", "failed", "unknown"])
async def test_only_a_running_run_gets_any(s: RunScene, state: str) -> None:
    if state == "queued":
        run_id = await s.run()
    elif state == "unknown":
        run_id = 2**62
    else:
        run_id = await running(s)
        await end(s, run_id, RunEnd.TIMED_OUT if state == "failed" else None)

    assert await add(s, run_id, NEW) is Stored.NOT_RUNNING
    assert await rows(s) == []


async def test_two_at_once_store_one_set(live: RunScene) -> None:
    run_id = await running(live)
    results = await asyncio.gather(*(add(live, run_id, NEW) for _ in range(4)))
    assert sorted(results) == [Stored.ALREADY_THERE] * 3 + [Stored.STORED]
    assert len(await rows(live)) == 1


# --- What cannot be stored ------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("path", replace(NEW, path="")),
        ("path", replace(NEW, path=MARK + "x" * 1_024)),
        ("path", replace(NEW, path=MARK + "\x00")),
        ("name", replace(NEW, name="")),
        ("name", replace(NEW, name="x" * 202)),
        ("line", replace(NEW, line=0)),
        ("line", replace(NEW, line=True)),
        ("line", replace(NEW, line=2**31)),
        ("attempts", replace(NEW, attempts=0)),
        ("attempts", replace(NEW, attempts=3)),
        ("attempts", replace(NONE, attempts=-1)),
        ("attempts", replace(NONE, attempts=True)),
        ("reason", replace(NEW, reason=NoTestReason.DECLINED)),
        ("reason", replace(NONE, reason=None)),
        ("reason", replace(NONE, reason="no_room")),  # type: ignore[arg-type]
        ("code", replace(NEW, code="")),
        ("code", replace(NEW, code=MARK + "\ud800")),
        ("code", replace(NEW, code=MARK + "x" * MAX_TEST_CODE)),
    ],
)
async def test_a_bad_one_is_refused_and_not_quoted(field: str, bad: NewTest) -> None:
    session: Any = None
    with pytest.raises(InvalidRecordError) as caught:
        await store.add_tests(session, TEST, 1, [bad])
    assert str(caught.value) == f"{field} cannot be stored"


async def test_too_many_or_two_for_one_function_are_refused() -> None:
    session: Any = None
    many = [replace(NEW, name=f"f{n}") for n in range(MAX_TESTS + 1)]
    with pytest.raises(InvalidRecordError, match="too many"):
        await store.add_tests(session, TEST, 1, many)
    with pytest.raises(InvalidRecordError, match="two tests for one function"):
        await store.add_tests(session, TEST, 1, [NEW, replace(NONE, name=NEW.name)])
    assert MAX_TARGETS <= MAX_TESTS


async def test_what_just_fits_is_stored(s: RunScene) -> None:
    """Our limits are not looser than those of the database."""
    longest = NewTest("é" * 1_024, "x" * 201, 2**31 - 1, 2, code="é" * MAX_TEST_CODE)
    run_id = await running(s)
    every = [
        replace(NONE, name=f"f{n}", reason=reason, attempts=n % 3)
        for n, reason in enumerate(NoTestReason)
    ]
    assert await add(s, run_id, longest, *every) is Stored.STORED
    assert len(await rows(s)) == 1 + len(every)


def test_the_reasons_are_those_of_the_generator() -> None:
    assert {one.value for one in NoTestReason} == {one.value for one in NoTest}


@pytest.mark.parametrize(
    ("name", "change", "constraint"),
    [
        ("sell", "path = ''", "path_length"),
        ("sell", "path = repeat('x', 1025)", "path_length"),
        ("sell", "name = repeat('x', 202)", "name_length"),
        ("sell", "line = 0", "line_positive"),
        ("Shop.buy", "status = 'x'", "status_known"),
        ("sell", "reason = 'x'", "reason_known"),
        ("sell", "reason = NULL", "no_test_has_a_reason"),
        ("Shop.buy", "reason = 'declined'", "no_test_has_a_reason"),
        ("sell", "attempts = -1", "attempts_in_range"),
        ("sell", "attempts = 3", "attempts_in_range"),
        ("Shop.buy", "attempts = 0", "attempts_in_range"),
        ("Shop.buy", "code = ''", "code_length"),
        ("Shop.buy", "code = repeat('x', 40001)", "code_length"),
        ("Shop.buy", "code_sha256 = 'x'", "code_is_sha256"),
        ("sell", "code_sha256 = repeat('a', 64)", "a_test_has_a_hash"),
        # Only said to be purged, or gone without a word.
        ("Shop.buy", "code_purged_at = now()", "code_or_purged"),
        ("Shop.buy", "code = NULL", "code_or_purged"),
        ("sell", "code = 'x'", "code_or_purged"),
        ("sell", "code_purged_at = now()", "code_or_purged"),
    ],
)
async def test_the_database_holds_the_limits_too(
    s: RunScene, name: str, change: str, constraint: str
) -> None:
    await add(s, await running(s), NEW, NONE)
    with pytest.raises(IntegrityError) as caught:
        await s.sql(
            f"UPDATE generated_tests SET {change} WHERE name = :name",  # noqa: S608
            name=name,
        )
    assert f"ck_generated_tests_{constraint}" in str(caught.value)


async def test_they_go_with_their_run(s: RunScene) -> None:
    await add(s, await running(s), NEW)
    await s.sql("DELETE FROM review_runs")
    assert await rows(s) == []


# --- Who is shown them ----------------------------------------------------------------


async def test_only_who_may_see_the_repository_is_shown_its_tests(s: RunScene) -> None:
    run_id = await running(s)
    await add(s, run_id, NEW)

    with pytest.raises(NotFoundError):
        await shown(s, s.t.bob, run_id)
    # The id of a run is no permission, whoever guesses it.
    assert await shown(s, s.t.bob, run_id, s.t.repo_c) == []
    assert await shown(s, s.t.alice, run_id, s.t.repo_b) == []
    assert await shown(s, s.t.alice, 2**62) == []
    assert len(await shown(s, s.t.alice, run_id)) == 1


async def test_a_new_owner_is_not_shown_the_former_owners_tests(s: RunScene) -> None:
    run_id = await running(s)
    await add(s, run_id, NEW)
    other = OTHER_INSTALLATION_ID
    await s.t.world.events().on_installation_repositories(
        envelope("installation_repositories", "added", at(5), installation_id=other),
        repositories_payload("added", at(5), REPO_A, installation_id=other),
    )
    s.t.world.clock.advance(seconds=1)
    await s.t.world.sync(s.t.alice, i4242={REPO_B: "read"})
    await s.t.world.sync(s.t.bob, i5151={REPO_A: "admin", REPO_C: "write"})

    assert await shown(s, s.t.bob, run_id) == []
    assert len(await rows(s)) == 1


async def test_a_run_id_is_a_number(s: RunScene) -> None:
    with pytest.raises(TypeError, match="a run id is a number"):
        await shown(s, s.t.alice, True)


@pytest.mark.parametrize("ctx", [TEST, UserContext(1), None], ids=repr)
async def test_reading_takes_a_grant_and_nothing_else(ctx: Any) -> None:
    session: Any = None
    with pytest.raises(TypeError, match="a RepoGrant is required"):
        await store.list_tests(session, ctx, 1)


@pytest.mark.parametrize("ctx", [UserContext(1), 1, None], ids=repr)
async def test_writing_is_for_the_system(ctx: Any) -> None:
    session: Any = None
    for attempt in (
        store.add_tests(session, ctx, 1, [NEW]),
        store.purge_test_code(session, ctx, before=NOW),
    ):
        with pytest.raises(TypeError, match="a SystemContext is required"):
            await attempt


# --- After 30 days --------------------------------------------------------------------


async def test_the_code_goes_and_the_rest_stays(
    s: RunScene, session_factory: SessionFactory
) -> None:
    await add(s, await running(s), NEW, NONE)
    await add(s, await running(s, number=8), NEW)
    old, none, recent = await rows(s)
    await s.sql(
        "UPDATE generated_tests SET created_at = now() - interval '30 days 1 minute' "
        "WHERE review_run_id = :run",
        run=old.review_run_id,
    )
    service = RetentionService(session_factory)

    # One row: where there is no test there was no code.
    assert await service.purge() == 1
    assert await service.purge() == 0

    purged, same, kept = await rows(s)
    assert (purged.code, purged.code_purged_at is None) == (None, False)
    for name in ("path", "name", "line", "status", "attempts", "code_sha256"):
        assert getattr(purged, name) == getattr(old, name)
    assert (same.reason, same.code_purged_at) == (none.reason, None)
    assert kept == recent


async def test_exactly_that_old_is_not_older(s: RunScene) -> None:
    await add(s, await running(s), NEW)
    await s.sql("UPDATE generated_tests SET created_at = :at", at=NOW)
    for before, purged in ((NOW, 0), (NOW + timedelta(seconds=1), 1)):
        async with s.t.world.factory() as session, session.begin():
            found = await store.purge_test_code(session, TEST, before=before)
        assert found == purged


# --- The migration --------------------------------------------------------------------


async def test_the_way_down_is_closed_while_there_are_tests(
    db_engine: AsyncEngine, live: RunScene
) -> None:
    await add(live, await running(live), NONE)

    with pytest.raises(IntegrityError, match="0016 has to stay"):
        await downgrade_test_database(db_engine, "0015")
    assert len(await rows(live)) == 1

    async def tables() -> set[str]:
        async with db_engine.connect() as connection:
            return await connection.run_sync(
                lambda sync: set(inspect(sync).get_table_names())
            )

    await live.sql("DELETE FROM generated_tests")
    await downgrade_test_database(db_engine, "0015")
    try:
        before = await tables()
    finally:
        await upgrade_test_database(db_engine)
    after = {"alembic_version", *APP_TABLES}
    assert before == after - {"generated_tests", "sandbox_executions"}
    assert await tables() == after
