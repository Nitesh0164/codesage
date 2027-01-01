"""What a review found and looked at: storing, showing, purging.

The real data layer on PostgreSQL, in the world of ``support.authz.two_tenants``:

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
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.permissions import Permission
from app.core.errors import NotFoundError
from app.models import (
    RunEnd,
    StoredFinding,
    ToolCallRecord,
    ToolName,
    ToolOutcome,
)
from app.repositories import findings as store
from app.repositories.context import StaleGrantError, UserContext
from app.repositories.findings import (
    InvalidRecordError,
    NewFinding,
    NewToolCall,
    Stored,
)
from app.repositories.run_processing import end_run, start_run
from app.review.findings import Category, Finding, Severity, Source
from app.review.merge import MAX_FINDINGS
from app.services.sessions import SignedInUser
from support.access import MAX_AGE
from support.accounts import SessionFactory
from support.database import (
    APP_TABLES,
    downgrade_test_database,
    upgrade_test_database,
)
from support.installations import (
    INSTALLATION_ID,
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
CODE = "CODE-MARKER-91ab"


def digest(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()


FINDING = Finding(
    path="src/app.py",
    line=3,
    end_line=4,
    severity=Severity.HIGH,
    category=Category.BUG,
    source=Source.MODEL,
    confidence=0.8,
    title=f"{CODE} title",
    message=f"{CODE} message",
    suggestion=f"{CODE} suggestion",
)
NEW = NewFinding(FINDING, digest("one"), snippet=f"{CODE}\nb\nc\nd\ne")
CALL = NewToolCall(
    step=1,
    tool=ToolName.READ_FILE,
    outcome=ToolOutcome.OK,
    duration_ms=12,
    path="src/app.py",
    lines=(1, 60),
    result_sha256=digest("result"),
)


def finding(**changes: Any) -> NewFinding:
    return replace(NEW, finding=replace(FINDING, **changes))


@pytest.fixture
async def s(session_factory: SessionFactory) -> RunScene:
    return await run_scene(session_factory)


@pytest.fixture
async def live(committing_sessions: SessionFactory) -> RunScene:
    return await run_scene(committing_sessions)


# --- Helpers ---------------------------------------------------------------------


async def running(s: RunScene, **changes: Any) -> int:
    run_id = await s.run(**changes)
    async with s.t.world.factory() as session, session.begin():
        assert await start_run(session, TEST, run_id, accepted_since=LONG_AGO, now=NOW)
    return run_id


async def end(s: RunScene, run_id: int, how: RunEnd | None = None) -> None:
    async with s.t.world.factory() as session, session.begin():
        assert await end_run(session, TEST, run_id, how, now=NOW)


async def add(s: RunScene, run_id: int, *new: NewFinding) -> Stored:
    async with s.t.world.factory() as session, session.begin():
        return await store.add_findings(session, TEST, run_id, new or (NEW,))


async def call(s: RunScene, run_id: int, new: NewToolCall = CALL) -> bool:
    async with s.t.world.factory() as session, session.begin():
        return await store.add_tool_call(session, TEST, run_id, new)


async def purge(s: RunScene, before: datetime) -> int:
    async with s.t.world.factory() as session, session.begin():
        return await store.purge_code(session, TEST, before=before)


async def count(s: RunScene, table: str) -> int:
    async with s.t.world.factory() as session:
        found = await session.execute(text(f"SELECT count(*) FROM {table}"))  # noqa: S608
        return int(found.scalar_one())


async def shown(
    s: RunScene, user: SignedInUser, run_id: int, repository_id: int | None = None
) -> tuple[list[StoredFinding], list[ToolCallRecord]]:
    async with s.t.world.factory() as session, session.begin():
        grant = await s.t.world.authorizer().require_repo_access(
            session, user, repository_id or s.t.repo_a, Permission.READ
        )
        return (
            await store.list_findings(session, grant, run_id),
            await store.list_tool_calls(session, grant, run_id),
        )


async def move_701_to(s: RunScene, installation_id: int, minute: int) -> None:
    await s.t.world.events().on_installation_repositories(
        envelope(
            "installation_repositories",
            "added",
            at(minute),
            installation_id=installation_id,
        ),
        repositories_payload(
            "added", at(minute), REPO_A, installation_id=installation_id
        ),
    )
    s.t.world.clock.advance(seconds=1)


async def bob_gets_701(s: RunScene) -> None:
    await move_701_to(s, OTHER_INSTALLATION_ID, 5)
    await s.t.world.sync(s.t.alice, i4242={REPO_B: "read"})
    await s.t.world.sync(s.t.bob, i5151={REPO_A: "admin", REPO_C: "write"})


# --- Storing ----------------------------------------------------------------------


async def test_everything_of_a_finding_is_stored_and_shown(s: RunScene) -> None:
    run_id = await running(s)
    bare = finding(suggestion=None, rule="S608", source=Source.BANDIT)

    assert await add(s, run_id, NEW, replace(bare, snippet=None)) is Stored.STORED

    (first, second), _ = await shown(s, s.t.alice, run_id)
    for name in ("path", "line", "end_line", "confidence", "title", "message"):
        assert getattr(first, name) == getattr(FINDING, name)
    assert (first.severity, first.category, first.source) == ("high", "bug", "model")
    assert (first.rule, first.suggestion) == (None, FINDING.suggestion)
    assert (first.snippet, first.fingerprint) == (NEW.snippet, NEW.fingerprint)
    assert (first.review_run_id, first.code_purged_at) == (run_id, None)
    assert (second.source, second.rule) == ("bandit", "S608")
    assert (second.suggestion, second.snippet) == (None, None)


async def test_the_order_of_the_findings_stays(s: RunScene) -> None:
    run_id = await running(s)
    lines = [5, 1, 9, 3, 7, 2, 8, 4, 6, 15, 11, 10, 14, 12, 13]
    assert len(lines) == MAX_FINDINGS

    await add(s, run_id, *(finding(line=n, end_line=n) for n in lines))

    found, _ = await shown(s, s.t.alice, run_id)
    assert [one.line for one in found] == lines


async def test_a_run_gets_its_findings_once(s: RunScene) -> None:
    run_id = await running(s)
    assert await add(s, run_id) is Stored.STORED

    assert await add(s, run_id, NEW, NEW) is Stored.ALREADY_THERE
    assert await add(s, run_id, finding(line=1)) is Stored.ALREADY_THERE

    found, _ = await shown(s, s.t.alice, run_id)
    assert [one.line for one in found] == [3]
    # Another run of the same pull request has its own.
    assert await add(s, await running(s, number=8)) is Stored.STORED


async def test_a_run_without_findings(s: RunScene) -> None:
    run_id = await running(s)
    async with s.t.world.factory() as session, session.begin():
        assert await store.add_findings(session, TEST, run_id, []) is Stored.STORED
    assert await count(s, "findings") == 0


@pytest.mark.parametrize("state", ["queued", "completed", "failed", "unknown"])
async def test_only_a_running_run_gets_anything(s: RunScene, state: str) -> None:
    if state == "queued":
        run_id = await s.run()
    elif state == "unknown":
        run_id = 2**62
    else:
        run_id = await running(s)
        await end(s, run_id, RunEnd.TIMED_OUT if state == "failed" else None)

    assert await add(s, run_id) is Stored.NOT_RUNNING
    assert await call(s, run_id) is False

    assert await count(s, "findings") == await count(s, "tool_calls") == 0


async def test_two_at_once_store_one_set(live: RunScene) -> None:
    run_id = await running(live)

    results = await asyncio.gather(*(add(live, run_id) for _ in range(4)))

    assert sorted(results) == [Stored.ALREADY_THERE] * 3 + [Stored.STORED]
    assert await count(live, "findings") == 1


async def test_a_run_cannot_end_while_its_findings_are_stored(live: RunScene) -> None:
    run_id = await running(live)
    async with live.t.world.factory() as session, session.begin():
        assert await store.add_findings(session, TEST, run_id, [NEW]) is Stored.STORED
        # A tool call needs the key of the run only, and does not wait.
        assert await asyncio.wait_for(call(live, run_id), 10)
        ending = asyncio.create_task(end(live, run_id))
        done, _ = await asyncio.wait({ending}, timeout=0.5)
        assert not done
    await asyncio.wait_for(ending, 10)
    assert await add(live, run_id) is Stored.NOT_RUNNING


# --- Tool calls --------------------------------------------------------------------


async def test_tool_calls_are_shown_in_order(s: RunScene) -> None:
    run_id = await running(s)
    refused = NewToolCall(2, ToolName.UNKNOWN, ToolOutcome.REFUSED, 0)
    slow = NewToolCall(3, ToolName.RUN_LINTER, ToolOutcome.TIMED_OUT, 9, path="b.py")
    for new in (CALL, refused, slow):
        assert await call(s, run_id, new) is True

    _, calls = await shown(s, s.t.alice, run_id)

    assert [
        (c.step, c.tool, c.outcome, c.path, c.line_start, c.line_end, c.duration_ms)
        for c in calls
    ] == [
        (1, "read_file", "ok", "src/app.py", 1, 60, 12),
        (2, "unknown", "refused", None, None, None, 0),
        (3, "run_linter", "timed_out", "b.py", None, None, 9),
    ]
    assert [c.result_sha256 for c in calls] == [digest("result"), None, None]


def test_there_is_no_place_for_content_or_arguments() -> None:
    assert set(ToolCallRecord.__table__.columns.keys()) == {
        "id",
        "review_run_id",
        "step",
        "tool",
        "path",
        "line_start",
        "line_end",
        "result_sha256",
        "outcome",
        "duration_ms",
        "created_at",
    }


# --- What cannot be stored -----------------------------------------------------------

BAD_FINDINGS: list[tuple[str, Any]] = [
    ("line", finding(line=0)),
    ("line", finding(line=5)),
    ("line", finding(end_line=2**31)),
    ("line", finding(line=True)),
    ("severity", finding(severity="high")),
    ("category", finding(category=CODE)),
    ("source", finding(source=CODE)),
    ("confidence", finding(confidence=1.01)),
    ("confidence", finding(confidence=-0.1)),
    ("confidence", finding(confidence=float("nan"))),
    ("path", finding(path="")),
    ("path", finding(path=CODE + "x" * 1_024)),
    ("rule", finding(rule="")),
    ("rule", finding(rule=CODE + "x" * 64)),
    ("title", finding(title="")),
    ("title", finding(title=CODE + "x" * 200)),
    ("title", finding(title=None)),
    ("title", finding(title=CODE + "\x00")),
    ("message", finding(message="")),
    ("message", finding(message=CODE + "x" * 2_000)),
    ("message", finding(message=CODE + "\ud800")),
    ("suggestion", finding(suggestion=CODE + "x" * 4_000)),
    ("snippet", replace(NEW, snippet=CODE + "x" * 2_000)),
    ("snippet", replace(NEW, snippet=CODE + "\n" * 5)),
    ("snippet", replace(NEW, snippet=CODE + "\r" * 5)),
    ("fingerprint", replace(NEW, fingerprint=CODE)),
    ("fingerprint", replace(NEW, fingerprint="A" * 64)),
    ("fingerprint", replace(NEW, fingerprint="a" * 64 + "\n")),
]


@pytest.mark.parametrize(
    ("field", "bad"), BAD_FINDINGS, ids=[f"{i}" for i in range(len(BAD_FINDINGS))]
)
async def test_a_bad_finding_is_refused_and_not_quoted(
    s: RunScene, field: str, bad: NewFinding
) -> None:
    run_id = await running(s)

    with pytest.raises(InvalidRecordError) as caught:
        await add(s, run_id, NEW, bad)

    assert str(caught.value) == f"{field} cannot be stored"
    assert await count(s, "findings") == 0


async def test_more_findings_than_are_shown_are_refused(s: RunScene) -> None:
    run_id = await running(s)
    with pytest.raises(InvalidRecordError, match="too many"):
        await add(s, run_id, *[NEW] * (MAX_FINDINGS + 1))


async def test_what_just_fits_is_stored(s: RunScene) -> None:
    """Our limits are not looser than those of the database."""
    run_id = await running(s)
    longest = finding(
        path="p" * 1_024,
        rule="r" * 64,
        title="é" * 200,
        message="é" * 2_000,
        suggestion="é" * 4_000,
        confidence=1,
        end_line=2**31 - 1,
    )
    smallest = finding(line=1, end_line=1, confidence=0, suggestion="")
    await add(
        s,
        run_id,
        replace(longest, snippet="é" * 1_996 + "\n" * 4),
        replace(smallest, snippet="\r\n" * 4),
    )
    assert await count(s, "findings") == 2


BAD_CALLS: list[tuple[str, dict[str, Any]]] = [
    ("step", {"step": 0}),
    ("step", {"step": True}),
    ("tool", {"tool": CODE}),
    ("tool", {"tool": ToolName.UNKNOWN}),
    ("outcome", {"outcome": CODE}),
    ("duration_ms", {"duration_ms": -1}),
    # What the model wrote in a refused call is not kept.
    ("path", {"outcome": ToolOutcome.REFUSED, "result_sha256": None}),
    ("path", {"path": CODE + "x" * 1_024}),
    ("lines", {"path": None}),
    ("lines", {"lines": (0, 1)}),
    ("lines", {"lines": (2, 1)}),
    ("result_sha256", {"result_sha256": None}),
    ("result_sha256", {"result_sha256": CODE}),
    ("result_sha256", {"outcome": ToolOutcome.FAILED}),
]


@pytest.mark.parametrize(("field", "changes"), BAD_CALLS, ids=str)
async def test_a_bad_tool_call_is_refused_and_not_quoted(
    s: RunScene, field: str, changes: dict[str, Any]
) -> None:
    run_id = await running(s)
    with pytest.raises(InvalidRecordError) as caught:
        await call(s, run_id, replace(CALL, **changes))
    assert str(caught.value) == f"{field} cannot be stored"


@pytest.mark.parametrize(
    ("change", "constraint"),
    [
        ("line = 0", "lines_in_order"),
        ("end_line = 1", "lines_in_order"),
        ("severity = 'x'", "severity_known"),
        ("category = 'x'", "category_known"),
        ("source = 'x'", "source_known"),
        ("confidence = 1.1", "confidence_in_range"),
        ("confidence = 'NaN'", "confidence_in_range"),
        ("fingerprint = repeat('A', 64)", "fingerprint_is_sha256"),
        ("path = ''", "path_length"),
        ("path = repeat('x', 1025)", "path_length"),
        ("rule = repeat('x', 65)", "rule_length"),
        ("title = repeat('x', 201)", "title_length"),
        ("message = repeat('x', 2001)", "message_length"),
        ("suggestion = repeat('x', 4001)", "suggestion_length"),
        ("snippet = repeat('x', 2001)", "snippet_is_short"),
        (r"snippet = E'1\n2\r\n3\r4\n5\n6'", "snippet_is_short"),
        # Purged in part, or only said to be.
        ("title = NULL", "purged_as_a_whole"),
        ("message = NULL", "purged_as_a_whole"),
        ("code_purged_at = now()", "purged_as_a_whole"),
        *(
            (
                "code_purged_at = now(), "
                + ", ".join(
                    f"{name} = NULL"
                    for name in ("title", "message", "suggestion", "snippet")
                    if name != kept
                ),
                "purged_as_a_whole",
            )
            for kept in ("title", "message", "suggestion", "snippet")
        ),
    ],
)
async def test_the_database_holds_the_limits_of_a_finding_too(
    s: RunScene, change: str, constraint: str
) -> None:
    await add(s, await running(s))
    with pytest.raises(IntegrityError, match=f"ck_findings_{constraint}"):
        await s.sql(f"UPDATE findings SET {change}")  # noqa: S608


@pytest.mark.parametrize(
    ("change", "constraint"),
    [
        ("step = 0", "step_positive"),
        ("tool = 'x'", "tool_known"),
        ("outcome = 'x', result_sha256 = NULL", "outcome_known"),
        ("tool = 'unknown'", "unknown_ran"),
        ("outcome = 'refused', result_sha256 = NULL", "refused_says_nothing"),
        ("path = ''", "path_length"),
        ("path = NULL", "lines_of_a_file"),
        ("line_start = NULL", "lines_of_a_file"),
        ("line_end = NULL", "lines_of_a_file"),
        ("line_start = 0", "lines_of_a_file"),
        ("line_start = 61", "lines_of_a_file"),
        ("result_sha256 = NULL", "result_when_ok"),
        ("outcome = 'failed'", "result_when_ok"),
        ("result_sha256 = 'x'", "result_is_sha256"),
        ("duration_ms = -1", "duration_not_negative"),
    ],
)
async def test_the_database_holds_the_limits_of_a_tool_call_too(
    s: RunScene, change: str, constraint: str
) -> None:
    await call(s, await running(s))
    with pytest.raises(IntegrityError, match=f"ck_tool_calls_{constraint}"):
        await s.sql(f"UPDATE tool_calls SET {change}")  # noqa: S608


async def test_both_go_with_their_run(s: RunScene) -> None:
    run_id = await running(s)
    await add(s, run_id)
    await call(s, run_id)
    await s.sql("DELETE FROM review_runs")
    assert await count(s, "findings") == await count(s, "tool_calls") == 0


# --- Who is shown them ---------------------------------------------------------------


@pytest.fixture
async def filled(s: RunScene) -> tuple[RunScene, int]:
    """A completed run of Alice's 701."""
    run_id = await running(s)
    await add(s, run_id)
    await call(s, run_id)
    await end(s, run_id)
    return s, run_id


async def test_nobody_without_access_is_shown_anything(
    filled: tuple[RunScene, int],
) -> None:
    s, run_id = filled
    with pytest.raises(NotFoundError):
        await shown(s, s.t.bob, run_id)


async def test_a_run_of_another_repository_is_an_empty_answer(
    filled: tuple[RunScene, int],
) -> None:
    """The id of a run is no permission, whoever guesses it."""
    s, run_id = filled
    # Bob asks through his own repository, Alice through her other one.
    assert await shown(s, s.t.bob, run_id, s.t.repo_c) == ([], [])
    assert await shown(s, s.t.alice, run_id, s.t.repo_b) == ([], [])
    # The same answer as for a run that does not exist.
    assert await shown(s, s.t.alice, 2**62) == ([], [])


async def test_only_the_run_that_was_asked_for(filled: tuple[RunScene, int]) -> None:
    s, run_id = filled
    other = await running(s, number=8)
    await add(s, other, finding(line=1))

    found, calls = await shown(s, s.t.alice, other)
    assert ([one.line for one in found], calls) == ([1], [])
    found, calls = await shown(s, s.t.alice, run_id)
    assert ([one.line for one in found], len(calls)) == ([3], 1)


async def test_a_new_owner_is_not_shown_the_former_owners_findings(
    filled: tuple[RunScene, int],
) -> None:
    s, run_id = filled
    await bob_gets_701(s)

    assert await shown(s, s.t.bob, run_id) == ([], [])
    with pytest.raises(NotFoundError):
        await shown(s, s.t.alice, run_id)

    # Kept, for when it comes back.
    await move_701_to(s, INSTALLATION_ID, 6)
    await s.t.world.sync(s.t.alice, i4242={REPO_A: "read", REPO_B: "read"})
    await s.t.world.sync(s.t.bob, i5151={REPO_C: "write"})
    found, calls = await shown(s, s.t.alice, run_id)
    assert (len(found), len(calls)) == (1, 1)


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE repositories SET installation_id = (SELECT id FROM installations "
        "WHERE github_installation_id = 5151) WHERE id = :id",
        "UPDATE repositories SET removed_at = now() WHERE id = :id",
        "UPDATE installations SET suspended_at = now() WHERE id = "
        "(SELECT installation_id FROM repositories WHERE id = :id)",
        "UPDATE installations SET uninstalled_at = now() WHERE id = "
        "(SELECT installation_id FROM repositories WHERE id = :id)",
    ],
    ids=["moved", "removed", "suspended", "uninstalled"],
)
async def test_what_ends_after_the_check_counts_all_the_same(
    filled: tuple[RunScene, int], change: str
) -> None:
    s, run_id = filled
    # With a consent the database would refuse the first two.
    await s.withdraw()
    async with s.t.world.factory() as session, session.begin():
        grant = await s.t.world.authorizer().require_repo_access(
            session, s.t.alice, s.t.repo_a, Permission.READ
        )
        assert await store.list_findings(session, grant, run_id)
        assert await store.list_tool_calls(session, grant, run_id)

        await session.execute(text(change), {"id": s.t.repo_a})

        assert await store.list_findings(session, grant, run_id) == []
        assert await store.list_tool_calls(session, grant, run_id) == []


async def test_access_that_is_too_old_shows_nothing(
    filled: tuple[RunScene, int],
) -> None:
    s, run_id = filled
    s.t.world.clock.advance(seconds=MAX_AGE.total_seconds() + 1)
    with pytest.raises(NotFoundError):
        await shown(s, s.t.alice, run_id)


async def test_a_grant_of_another_request_shows_nothing(
    filled: tuple[RunScene, int],
) -> None:
    s, run_id = filled
    async with s.t.world.factory() as session, session.begin():
        earlier = await s.t.world.authorizer().require_repo_access(
            session, s.t.alice, s.t.repo_a, Permission.ADMIN
        )
    async with s.t.world.factory() as session, session.begin():
        with pytest.raises(StaleGrantError):
            await store.list_findings(session, earlier, run_id)
        with pytest.raises(StaleGrantError):
            await store.list_tool_calls(session, earlier, run_id)


@pytest.mark.parametrize("ctx", [TEST, UserContext(1), 1, None], ids=repr)
async def test_reading_takes_a_grant_and_nothing_else(ctx: Any) -> None:
    session: Any = None
    with pytest.raises(TypeError, match="a RepoGrant is required"):
        await store.list_findings(session, ctx, 1)
    with pytest.raises(TypeError, match="a RepoGrant is required"):
        await store.list_tool_calls(session, ctx, 1)


@pytest.mark.parametrize("ctx", [UserContext(1), 1, None], ids=repr)
async def test_writing_is_for_the_system(ctx: Any) -> None:
    session: Any = None
    ids = {"repository_id": 1, "installation_id": 1, "pull_request_number": 1}
    for attempt in (
        store.add_findings(session, ctx, 1, [NEW]),
        store.add_tool_call(session, ctx, 1, CALL),
        store.purge_code(session, ctx, before=NOW),
        store.known_fingerprints(session, ctx, **ids),
    ):
        with pytest.raises(TypeError, match="a SystemContext is required"):
            await attempt


# --- After 30 days ------------------------------------------------------------------


async def test_the_code_goes_and_the_rest_stays(s: RunScene) -> None:
    run_id = await running(s)
    await add(s, run_id, NEW, finding(suggestion=None))
    await s.sql("UPDATE findings SET created_at = :at", at=NOW - timedelta(days=30))

    # Not yet: exactly that old is not older.
    assert await purge(s, NOW - timedelta(days=30)) == 0
    assert await purge(s, NOW) == 2
    # Nothing is left to do.
    assert await purge(s, NOW) == 0

    (first, _), _ = await shown(s, s.t.alice, run_id)
    assert first.code_purged_at is not None
    assert [first.title, first.message, first.suggestion, first.snippet] == [None] * 4
    assert (first.path, first.line, first.severity) == ("src/app.py", 3, "high")
    assert first.fingerprint == NEW.fingerprint
    async with s.t.world.factory() as session:
        rows = await session.execute(text("SELECT f::text FROM findings f"))
        assert CODE not in str(rows.all())


async def test_newer_findings_keep_their_code(s: RunScene) -> None:
    old, new = await running(s), await running(s, number=8)
    await add(s, old)
    await add(s, new)
    await s.sql(
        "UPDATE findings SET created_at = :at WHERE review_run_id = :run",
        at=NOW - timedelta(days=31),
        run=old,
    )

    assert await purge(s, NOW - timedelta(days=30)) == 1

    (kept,), _ = await shown(s, s.t.alice, new)
    assert (kept.title, kept.code_purged_at) == (FINDING.title, None)


# --- What was said before ------------------------------------------------------------


async def test_known_are_the_findings_of_completed_reviews_of_this_pull_request(
    s: RunScene,
) -> None:
    async def reviewed(name: str, how: RunEnd | None = None, **changes: Any) -> int:
        run_id = await running(s, **changes)
        new = replace(NEW, fingerprint=digest(name))
        await add(s, run_id, new, new)
        await end(s, run_id, how)
        return run_id

    run_id = await reviewed("first")
    await reviewed("second")
    await reviewed("failed", RunEnd.TIMED_OUT)
    await reviewed("other pull request", number=8)
    still = await running(s)
    await add(s, still, replace(NEW, fingerprint=digest("under way")))
    row = await s.row(run_id)
    where = {
        "repository_id": row.repository_id,
        "installation_id": row.installation_id,
        "pull_request_number": 7,
    }

    async def known(**changes: int) -> frozenset[str]:
        async with s.t.world.factory() as session:
            return await store.known_fingerprints(session, TEST, **(where | changes))

    assert await known() == {digest("first"), digest("second")}
    # They outlive the code.
    await purge(s, datetime(2100, 1, 1, tzinfo=UTC))
    assert await known() == {digest("first"), digest("second")}
    assert await known(repository_id=s.t.repo_b) == frozenset()
    # Nor does a new owner inherit them.
    assert await known(installation_id=row.installation_id + 1) == frozenset()


# --- No content by accident ----------------------------------------------------------


async def test_no_repr_holds_code(s: RunScene) -> None:
    run_id = await running(s)
    await add(s, run_id)
    (stored,), _ = await shown(s, s.t.alice, run_id)
    assert CODE not in repr((NEW, stored))


async def test_an_error_of_the_database_carries_the_row(live: RunScene) -> None:
    """The reason everything is checked first. The text of the error is clean, but
    below it PostgreSQL's own one quotes the whole row."""
    await add(live, await running(live))
    with pytest.raises(DBAPIError) as caught:
        await live.sql("UPDATE findings SET line = 0")
    assert CODE not in str(caught.value)
    below = caught.value.orig.__cause__ if caught.value.orig else None
    assert CODE in str(getattr(below, "detail", ""))


# --- How many files -----------------------------------------------------------------


async def test_the_files_of_a_run_are_counted_together_or_not_at_all(
    s: RunScene,
) -> None:
    run_id = await running(s)
    assert (await s.row(run_id)).files_reviewed is None

    await s.sql("UPDATE review_runs SET files_reviewed = 0, files_left_out = 3")
    await end(s, run_id)
    row = await s.row(run_id)
    assert (row.files_reviewed, row.files_left_out) == (0, 3)


@pytest.mark.parametrize("values", ["(1, NULL)", "(NULL, 1)", "(-1, 1)", "(1, -1)"])
async def test_a_half_count_is_refused(s: RunScene, values: str) -> None:
    await running(s)
    with pytest.raises(IntegrityError, match="files_counted_together"):
        await s.sql(
            f"UPDATE review_runs SET (files_reviewed, files_left_out) = {values}"  # noqa: S608
        )


# --- The migration -------------------------------------------------------------------


async def test_the_way_down_is_closed_while_there_are_findings(
    db_engine: AsyncEngine, live: RunScene
) -> None:
    run_id = await running(live)
    await add(live, run_id)
    await call(live, run_id)

    with pytest.raises(IntegrityError, match="0015 has to stay"):
        await downgrade_test_database(db_engine, "0014")
    assert await count(live, "findings") == 1

    async def tables() -> set[str]:
        async with db_engine.connect() as connection:
            return await connection.run_sync(
                lambda sync: set(inspect(sync).get_table_names())
            )

    await live.sql("DELETE FROM findings")
    await downgrade_test_database(db_engine, "0014")
    try:
        before = await tables()
        async with db_engine.connect() as connection:
            columns = await connection.run_sync(
                lambda sync: {
                    column["name"]
                    for column in inspect(sync).get_columns("review_runs")
                }
            )
    finally:
        await upgrade_test_database(db_engine)
    after = {"alembic_version", *APP_TABLES}
    assert before == after - {
        "findings",
        "tool_calls",
        "generated_tests",
        "sandbox_executions",
    }
    assert not {"files_reviewed", "files_left_out"} & columns
    assert await tables() == after
