"""One review run from ``queued`` to its end, with everything that can stop it."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from structlog.testing import capture_logs

from app.github.errors import (
    GitHubAppAuthenticationError,
    GitHubUnavailableError,
    InstallationAccessDeniedError,
    InstallationNotFoundError,
    PermissionEndedError,
)
from app.github.pulls import Missing, NotText, PullChanged, TooLarge, TooManyFiles
from app.models import ReviewRunStatus, RunEnd
from app.repositories.run_processing import (
    end_overdue,
    end_run,
    note_commits,
    queued_runs,
    start_run,
    was_reviewed,
)
from app.review.diff import FileStatus
from app.services import run_processing
from app.services.review_quota import QuotaDefaults
from app.services.run_processing import (
    BUSY,
    COMPLETED,
    MAX_AT_ONCE,
    NOT_QUEUED,
    RUN_TIMEOUT,
    STORING_TIME,
    STUCK_AFTER,
    TAKEN_OVER,
    RunSweep,
)
from support.accounts import SessionFactory
from support.database import downgrade_test_database, upgrade_test_database
from support.installations import INSTALLATION_ID, REPO_A, REPO_B
from support.runs import REVIEWED, RunScene, added, pull, run_scene, sha

pytestmark = pytest.mark.db

LEAK = "leak-marker-5c1e"
CODE = "def one():\n    return 1\n"


@pytest.fixture
async def s(session_factory: SessionFactory) -> RunScene:
    scene = await run_scene(session_factory)
    scene.github.add("app/one.py", CODE)
    scene.github.add("app/two.py", CODE)
    return scene


@pytest.fixture
async def live(committing_sessions: SessionFactory) -> RunScene:
    scene = await run_scene(committing_sessions)
    scene.github.add("app/one.py", CODE)
    return scene


# --- All the way ----------------------------------------------------------------------


async def test_a_run_is_read_and_handed_to_the_reviewer(s: RunScene) -> None:
    # DUMMY, TEST-ONLY VALUE - not a secret.
    # pragma: allowlist nextline secret
    secret = "ghp_" + "a1B2" * 9
    s.github.add("app/three.py", f'TOKEN = "{secret}"\n')
    s.github.entries += [added("README.md", "x\n"), added(".env", "A=1\n")]
    run_id = await s.run()

    assert await s.processor().process(run_id) == COMPLETED

    steps = ["token", "pull", "list", "app/one.py", "app/two.py", "app/three.py"]
    assert s.github.calls == steps
    assert s.github.refs == {sha("head")}
    (prepared,) = s.reviewer.seen
    assert [file.change.path for file in prepared.files] == steps[3:]
    assert dict(prepared.skipped) == {"not_python": 1, "sensitive_file": 1}
    assert secret in prepared.files[2].text
    assert secret not in prepared.files[2].context.text
    assert secret not in repr(prepared)
    row = await s.row(run_id)
    assert (row.status, row.end_reason) == ("completed", None)
    assert (row.head_sha, row.base_sha) == (sha("head"), sha("base"))
    assert row.started_at is not None
    assert row.finished_at is not None


async def test_the_pull_request_is_one_row_with_the_newest_commits(s: RunScene) -> None:
    await s.processor().process(await s.run())
    s.github.pulls = [pull("newer")]
    await s.processor().process(await s.run())

    async with s.t.world.factory() as session:
        found = (await session.execute(text("SELECT * FROM pull_requests"))).all()
    (row,) = found
    assert (row.repository_id, row.number) == (s.t.repo_a, 7)
    assert row.head_sha == sha("newer")


async def test_the_log_has_numbers_and_our_words_only(s: RunScene) -> None:
    s.github.add(f"app/{LEAK}.py", f"# {LEAK}\nx = 1\n")
    with capture_logs() as logs:
        await s.processor().process(await s.run())
    assert LEAK not in str(logs)
    (read,) = [line for line in logs if line["event"] == "pull_request_read"]
    assert (read["files"], read["skipped"]) == (3, {})
    (ended,) = [line for line in logs if line["event"] == "review_run_ended"]
    assert ended["outcome"] == COMPLETED


# --- Permission -----------------------------------------------------------------------

STEPS = ["token", "pull", "list", "app/one.py", "app/two.py"]


@pytest.mark.parametrize("step", STEPS)
async def test_after_a_withdrawal_nothing_more_is_asked(s: RunScene, step: str) -> None:
    s.github.during[step] = s.withdraw
    run_id = await s.run()

    assert await s.processor().process(run_id) == RunEnd.NOT_AUTHORIZED

    assert s.github.calls == STEPS[: STEPS.index(step) + 1]
    assert s.reviewer.seen == []
    assert await s.ended(run_id) == ("not_reviewed", "not_authorized")


async def test_without_permission_nobody_is_asked(s: RunScene) -> None:
    run_id = await s.run()
    await s.withdraw()
    assert await s.processor().process(run_id) == RunEnd.NOT_AUTHORIZED
    assert await s.processor(text_version="v2").process(await _again(s)) == (
        RunEnd.NOT_AUTHORIZED
    )
    assert s.github.calls == []


async def _again(s: RunScene) -> int:
    s.t.world.clock.advance(seconds=1)
    await s.t.world.consent().give(s.t.alice, s.t.repo_a, accepted_version="v1")
    await s.t.world.consent().enable_reviews(s.t.alice, s.t.repo_a)
    return await s.run()


@pytest.mark.parametrize("step", STEPS)
async def test_a_newer_push_takes_over(s: RunScene, step: str) -> None:
    newer: list[int] = []

    async def push() -> None:
        newer.append(await s.run())

    s.github.during[step] = push
    run_id = await s.run()

    assert await s.processor().process(run_id) == TAKEN_OVER

    assert s.github.calls == STEPS[: STEPS.index(step) + 1]
    assert await s.ended(run_id) == ("superseded", None)
    assert await s.ended(newer[0]) == ("queued", None)


async def test_a_push_during_the_review_keeps_the_run_superseded(s: RunScene) -> None:
    s.reviewer.during = s.run
    run_id = await s.run()
    assert await s.processor().process(run_id) == TAKEN_OVER
    assert await s.ended(run_id) == ("superseded", None)


async def test_a_change_while_the_list_was_read_asks_again_for_permission(
    s: RunScene,
) -> None:
    s.github.listings = [PullChanged()]
    s.github.during["list"] = s.withdraw
    assert await s.processor().process(await s.run()) == RunEnd.NOT_AUTHORIZED
    assert s.github.calls == ["token", "pull", "list"]


# --- Nothing to review ----------------------------------------------------------------


async def test_a_closed_pull_request(s: RunScene) -> None:
    s.github.pulls = [pull(state="closed")]
    run_id = await s.run()
    assert await s.processor().process(run_id) == RunEnd.PULL_REQUEST_CLOSED
    assert await s.ended(run_id) == ("not_reviewed", "pull_request_closed")
    assert s.github.calls == ["token", "pull"]


async def test_the_same_commits_are_reviewed_once(s: RunScene) -> None:
    await s.processor().process(await s.run())
    s.github.calls.clear()

    assert await s.processor().process(await s.run()) == RunEnd.ALREADY_REVIEWED
    assert s.github.calls == ["token", "pull", "list"]
    # Another pull request with the same commits, or another base, is not the same.
    assert await s.processor().process(await s.run(number=8)) == COMPLETED
    s.github.pulls = [pull(base_sha=sha("other base"))]
    assert await s.processor().process(await s.run()) == COMPLETED


async def test_a_failed_review_does_not_count_as_one(s: RunScene) -> None:
    s.reviewer.answer = RunEnd.INTERNAL_ERROR
    await s.processor().process(await s.run())
    s.reviewer.answer = REVIEWED
    assert await s.processor().process(await s.run()) == COMPLETED


@pytest.mark.parametrize("how", ["listing", "files", "lines"])
async def test_too_large(s: RunScene, how: str) -> None:
    if how == "listing":
        s.github.listings = [TooManyFiles(900, 300)]
    elif how == "files":
        s.github.add("app/three.py", CODE)
        s.github.add("app/four.py", CODE)
    else:
        s.github.add("app/long.py", "x = 1\n" * 60)
    assert await s.processor().process(await s.run()) == RunEnd.TOO_LARGE
    assert s.github.calls == ["token", "pull", "list"]


async def test_files_that_cannot_be_reviewed_are_counted(s: RunScene) -> None:
    s.github.entries = [added("a.py", CODE), added("b.py", CODE), added("c.py", CODE)]
    s.github.texts = {"a.py": NotText(), "b.py": TooLarge(), "c.py": Missing()}
    with capture_logs() as logs:
        end = await s.processor().process(await s.run())
    assert end == RunEnd.NOTHING_TO_REVIEW
    (read,) = [line for line in logs if line["event"] == "pull_request_read"]
    assert read["skipped"] == {"file_too_large": 1, "missing": 1, "not_text": 1}


async def test_more_ways_to_be_no_file_for_a_review(s: RunScene) -> None:
    generated = "# Generated by a tool. DO NOT EDIT.\nx = 1\n"
    renamed = added(
        "new.py",
        "",
        previous_path="old.py",
        status=FileStatus.RENAMED,
        patch=None,
        additions=0,
    )
    s.github.entries = [renamed, added("no_patch.py", CODE, patch=None)]
    s.github.add("gen.py", generated)
    with capture_logs() as logs:
        end = await s.processor().process(await s.run())
    assert end == RunEnd.NOTHING_TO_REVIEW
    (read,) = [line for line in logs if line["event"] == "pull_request_read"]
    assert read["skipped"] == {"generated": 1, "no_patch": 1, "nothing_changed": 1}
    # Nothing was fetched whose text nobody would look at.
    assert s.github.calls == ["token", "pull", "list", "gen.py"]


async def test_a_text_that_is_not_the_one_of_the_patch(s: RunScene) -> None:
    s.github.entries = [added("a.py", CODE), added("b.py", "x = 1\n")]
    s.github.texts = {"a.py": "something = 'else'\n", "b.py": "x = 1\n"}
    assert await s.processor().process(await s.run()) == COMPLETED
    assert dict(s.reviewer.seen[0].skipped) == {"other_version": 1}


async def test_a_change_that_does_not_fit(s: RunScene) -> None:
    line = "x = '" + "word " * 30 + "'\n"
    s.github.entries.clear()
    s.github.add("a.py", line * 45)
    wide = s.processor()
    wide._reader._limits = type(wide._reader._limits)(3, 50, 50_000)
    with capture_logs() as logs:
        assert await wide.process(await s.run()) == RunEnd.NOTHING_TO_REVIEW
    (read,) = [line for line in logs if line["event"] == "pull_request_read"]
    assert read["skipped"] == {"change_too_large": 1}


async def test_a_push_while_the_list_is_read(s: RunScene) -> None:
    s.github.pulls = [pull("old"), pull("new")]
    s.github.listings = [PullChanged()]
    run_id = await s.run()
    assert await s.processor().process(run_id) == COMPLETED
    assert (await s.row(run_id)).head_sha == sha("new")
    assert s.github.refs == {sha("new")}


async def test_it_does_not_chase_a_pull_request_for_ever(s: RunScene) -> None:
    s.github.listings = [PullChanged()] * 9
    run_id = await s.run()
    assert await s.processor().process(run_id) == RunEnd.KEPT_CHANGING
    assert s.github.calls.count("list") == 3
    assert await s.ended(run_id) == ("failed", "kept_changing")


async def test_closed_while_the_list_is_read(s: RunScene) -> None:
    s.github.pulls = [pull(), pull(state="closed")]
    s.github.listings = [PullChanged()]
    assert await s.processor().process(await s.run()) == RunEnd.PULL_REQUEST_CLOSED


# --- What goes wrong ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "end"),
    [
        (GitHubUnavailableError("timeout"), RunEnd.GITHUB_UNAVAILABLE),
        (GitHubAppAuthenticationError(LEAK), RunEnd.GITHUB_REFUSED),
        (InstallationAccessDeniedError(1, 403), RunEnd.GITHUB_REFUSED),
        (InstallationNotFoundError(1), RunEnd.GITHUB_REFUSED),
        (ValueError(LEAK), RunEnd.INTERNAL_ERROR),
    ],
)
@pytest.mark.parametrize("step", ["token", "app/one.py"])
async def test_an_error_ends_the_run(
    s: RunScene, error: Exception, end: RunEnd, step: str
) -> None:
    async def fail() -> None:
        raise error

    s.github.during[step] = fail
    run_id = await s.run()
    with capture_logs() as logs:
        assert await s.processor().process(run_id) == end

    assert await s.ended(run_id) == ("failed", end.value)
    assert LEAK not in str(logs)
    wrong_token = isinstance(error, GitHubAppAuthenticationError)
    assert s.auth.invalidated == ([INSTALLATION_ID] if wrong_token else [])


async def test_an_error_of_the_cache_does_not_hide_the_first(
    s: RunScene, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused() -> None:
        raise GitHubAppAuthenticationError

    async def down(_: int) -> int:
        raise ConnectionError(LEAK)

    s.github.during["pull"] = refused
    monkeypatch.setattr(s.auth, "invalidate_installation", down)
    with capture_logs() as logs:
        end = await s.processor().process(await s.run())
    assert end == RunEnd.GITHUB_REFUSED
    assert LEAK not in str(logs)


async def test_a_run_has_a_time_limit(live: RunScene) -> None:
    # With connections of its own: the limit may also hit a question to the database.
    async def hang() -> None:
        await asyncio.sleep(60)

    live.github.during["pull"] = hang
    run_id = await live.run()
    processor = live.processor(timeout=timedelta(seconds=0.5))
    assert await processor.process(run_id) == RunEnd.TIMED_OUT
    assert await live.ended(run_id) == ("failed", "timed_out")


@pytest.mark.parametrize("limit", [timedelta(0), STUCK_AFTER])
def test_a_limit_the_sweep_would_overtake_is_refused(limit: timedelta) -> None:
    from app.services.run_processing import RunProcessor

    with pytest.raises(ValueError, match="before the sweep"):
        RunProcessor(
            None,  # type: ignore[arg-type]
            auth=None,  # type: ignore[arg-type]
            reader=None,  # type: ignore[arg-type]
            reviewer=None,
            publisher=None,  # type: ignore[arg-type]
            text_version="v1",
            timeout=limit,
        )


async def test_a_stopped_worker_leaves_no_run_under_way(live: RunScene) -> None:
    reached = asyncio.Event()

    async def hang() -> None:
        reached.set()
        await asyncio.sleep(60)

    live.github.during["pull"] = hang
    run_id = await live.run()
    job = asyncio.create_task(live.processor().process(run_id))
    await reached.wait()
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert await live.ended(run_id) == ("failed", "interrupted")


async def test_stopped_while_the_end_is_written(live: RunScene) -> None:
    """The second cancellation must not take the end away either."""
    processor = live.processor()
    run_id = await live.run()
    async with live.t.world.factory() as blocker:
        await blocker.begin()

        async def lock() -> None:
            await blocker.execute(
                text("SELECT 1 FROM review_runs WHERE id = :id FOR UPDATE"),
                {"id": run_id},
            )

        live.reviewer.during = lock
        job = asyncio.create_task(processor.process(run_id))
        while not live.reviewer.seen:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        job.cancel()
        await asyncio.sleep(0.1)
        await blocker.rollback()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert await live.ended(run_id) == ("completed", None)


@pytest.mark.parametrize(
    ("error", "end", "forgotten"),
    [
        (PermissionEndedError(), ("not_reviewed", "not_authorized"), []),
        (
            GitHubAppAuthenticationError("x"),
            ("failed", "not_published"),
            [INSTALLATION_ID],
        ),
    ],
)
async def test_what_stops_the_publishing(
    s: RunScene, error: Exception, end: tuple[str, str], forgotten: list[int]
) -> None:
    s.publisher.error = error
    run_id = await s.run()
    await s.processor().process(run_id)
    assert await s.ended(run_id) == end
    assert s.auth.invalidated == forgotten


# --- Tests, after the review ----------------------------------------------------------


class Writer:
    """Stands in for ``AiTestWriter``."""

    def __init__(self, during: Callable[[], Awaitable[Any]] | None = None) -> None:
        self.during = during
        self.seconds: list[float] = []
        self.allowed: list[bool] = []

    async def write(self, _prepared: Any, *, still_allowed: Any, seconds: float) -> int:
        self.seconds.append(seconds)
        if self.during is not None:
            await self.during()
        self.allowed.append(await still_allowed())
        return 1


async def test_tests_come_after_a_published_review_and_before_its_end(
    s: RunScene,
) -> None:
    seen: list[Any] = []

    async def look() -> None:
        seen.append((len(s.publisher.published), await s.ended(run_id)))

    writer = Writer(look)
    run_id = await s.run()
    assert await s.processor(tests=writer).process(run_id) == COMPLETED
    assert seen == [(1, ("running", None))]
    assert writer.allowed == [True]
    assert await s.ended(run_id) == ("completed", None)
    # Shorter than what the run has: what was written is still stored.
    (seconds,) = writer.seconds
    limit = RUN_TIMEOUT.total_seconds() - STORING_TIME.total_seconds()
    assert limit - 30 < seconds < limit


@pytest.mark.parametrize("how", ["not_read", "no_review", "not_shown"])
async def test_without_a_finished_review_there_are_no_tests(
    s: RunScene, how: str
) -> None:
    if how == "not_read":
        s.github.pulls = [pull(state="closed")]
    elif how == "no_review":
        s.reviewer.answer = RunEnd.AI_UNAVAILABLE
    else:
        s.publisher.error = GitHubUnavailableError("x")
    writer = Writer()
    await s.processor(tests=writer).process(await s.run())
    assert writer.seconds == []


@pytest.mark.parametrize("how", ["too slow", "error", "its own timeout"])
async def test_a_finished_review_stays_one_whatever_happens_to_the_tests(
    s: RunScene, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    async def fail() -> None:
        if how == "too slow":
            await asyncio.sleep(60)
        raise TimeoutError if how == "its own timeout" else ValueError(LEAK)

    monkeypatch.setattr(run_processing, "STORING_TIME", timedelta(0))
    run_id = await s.run()
    processor = s.processor(tests=Writer(fail), timeout=timedelta(seconds=3))
    with capture_logs() as logs:
        assert await processor.process(run_id) == COMPLETED
    assert await s.ended(run_id) == ("completed", None)
    assert "tests_failed" in [line["event"] for line in logs]
    assert LEAK not in str(logs)


async def test_without_enough_time_no_test_is_begun(s: RunScene) -> None:
    writer = Writer()
    run_id = await s.run()
    processor = s.processor(tests=writer, timeout=2 * STORING_TIME)
    assert await processor.process(run_id) == COMPLETED
    assert writer.seconds == []


async def test_a_worker_stopped_during_the_tests_leaves_a_finished_review(
    live: RunScene,
) -> None:
    reached = asyncio.Event()

    async def hang() -> None:
        reached.set()
        await asyncio.sleep(60)

    run_id = await live.run()
    job = asyncio.create_task(live.processor(tests=Writer(hang)).process(run_id))
    await reached.wait()
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert await live.ended(run_id) == ("completed", None)


async def test_a_push_during_the_tests_stops_them(s: RunScene) -> None:
    writer = Writer(s.run)
    run_id = await s.run()
    assert await s.processor(tests=writer).process(run_id) == TAKEN_OVER
    assert writer.allowed == [False]
    assert (await s.ended(run_id))[0] == "superseded"


async def test_a_withdrawal_during_the_tests_stops_them(s: RunScene) -> None:
    writer = Writer(s.withdraw)
    run_id = await s.run()
    assert await s.processor(tests=writer).process(run_id) == COMPLETED
    assert writer.allowed == [False]


async def test_without_a_reviewer_nothing_is_fetched(s: RunScene) -> None:
    run_id = await s.run()
    end = await s.processor(reviewer=None).process(run_id)
    assert end == RunEnd.NO_REVIEWER
    assert s.github.calls == []
    assert await s.ended(run_id) == ("failed", "no_reviewer")


# --- Once, and not too many -----------------------------------------------------------


async def test_two_workers_and_one_run(live: RunScene) -> None:
    run_id = await live.run()
    ends = await asyncio.gather(
        *(live.processor().process(run_id) for _ in range(5)),
    )
    assert sorted(ends) == [COMPLETED, *[NOT_QUEUED] * 4]
    assert len(live.reviewer.seen) == 1


async def test_only_so_many_at_once(live: RunScene) -> None:
    runs = [await live.run(number=n + 1) for n in range(MAX_AT_ONCE + 1)]
    hold = asyncio.Event()

    async def wait() -> None:
        await hold.wait()

    live.github.during["token"] = wait
    processor = live.processor()
    jobs = [asyncio.create_task(processor.process(run)) for run in runs[:-1]]
    while len(live.github.calls) < MAX_AT_ONCE:
        await asyncio.sleep(0.01)

    assert await processor.process(runs[-1]) == BUSY
    assert await live.ended(runs[-1]) == ("queued", None)

    hold.set()
    assert await asyncio.gather(*jobs) == [COMPLETED] * MAX_AT_ONCE
    assert await processor.process(runs[-1]) == COMPLETED


async def test_a_run_that_waited_too_long_is_not_started(s: RunScene) -> None:
    run_id = await s.run()
    await s.sql(
        "UPDATE review_runs SET created_at = created_at - interval '61 minutes'"
    )
    assert await s.processor().process(run_id) == NOT_QUEUED
    assert s.github.calls == []
    await RunSweep(s.t.world.factory).sweep()
    assert await s.ended(run_id) == ("not_reviewed", "too_old")
    # It was never started, so it costs the account nothing.
    again = await s.accept(defaults=QuotaDefaults(1, 1))
    assert again.status is ReviewRunStatus.QUEUED


# --- The sweep ------------------------------------------------------------------------


async def test_the_sweep_ends_what_nobody_will_finish(s: RunScene) -> None:
    old, fresh, stuck, working = [await s.run(number=n) for n in (1, 2, 3, 4)]
    await s.sql(
        "UPDATE review_runs SET created_at = now() - interval '61 minutes' "
        "WHERE id = :id",
        id=old,
    )
    for run_id, minutes in ((stuck, 21), (working, 19)):
        await s.sql(
            "UPDATE review_runs SET status = 'running', "
            "started_at = now() - make_interval(mins => :m), "
            "created_at = now() - interval '2 hours' WHERE id = :id",
            id=run_id,
            m=minutes,
        )

    assert await RunSweep(s.t.world.factory).sweep() == [fresh]

    assert await s.ended(old) == ("not_reviewed", "too_old")
    assert await s.ended(stuck) == ("failed", "timed_out")
    assert await s.ended(working) == ("running", None)


async def test_the_oldest_runs_come_first(s: RunScene) -> None:
    runs = [await s.run(number=n + 1) for n in range(MAX_AT_ONCE + 2)]
    assert await RunSweep(s.t.world.factory).waiting() == runs[:MAX_AT_ONCE]


async def test_the_sweep_waits_for_nobody(live: RunScene) -> None:
    run_id = await live.run()
    await live.sql("UPDATE review_runs SET created_at = now() - interval '2 hours'")
    async with live.t.world.factory() as other, other.begin():
        await other.execute(text("SELECT 1 FROM review_runs FOR UPDATE"))
        async with asyncio.timeout(5):
            await RunSweep(live.t.world.factory).sweep()
    assert await live.ended(run_id) == ("queued", None)


# --- Taking over ----------------------------------------------------------------------


async def test_a_new_event_replaces_the_open_runs_of_its_pull_request(
    s: RunScene,
) -> None:
    first, other = await s.run(), await s.run(number=8)
    second = await s.run()
    assert await s.ended(first) == ("superseded", None)
    assert (await s.row(first)).finished_at is not None
    assert await s.ended(other) == ("queued", None)

    await s.processor().process(second)
    await s.run()
    # What has ended stays as it ended.
    assert await s.ended(second) == ("completed", None)


async def test_the_same_number_in_another_repository_is_another_pull_request(
    s: RunScene,
) -> None:
    s.t.world.clock.advance(seconds=1)
    await s.t.world.sync(s.t.alice, i4242={REPO_A: "admin", REPO_B: "admin"})
    await s.t.world.consent().give(s.t.alice, s.t.repo_b, accepted_version="v1")
    await s.t.world.consent().enable_reviews(s.t.alice, s.t.repo_b)
    other = (await s.accept(repository_id=s.t.repo_b)).run_id
    await s.accept()
    assert await s.ended(other) == ("queued", None)


async def test_what_was_reviewed_for_a_former_owner_does_not_count(
    s: RunScene,
) -> None:
    commits = {"head_sha": sha("head"), "base_sha": sha("base")}
    await s.processor().process(await s.run())
    (prepared,) = s.reviewer.seen
    former = replace(
        prepared.target, installation_id=prepared.target.installation_id + 1
    )
    async with s.t.world.factory() as session:
        assert await was_reviewed(session, _system(), prepared.target, **commits)
        assert not await was_reviewed(session, _system(), former, **commits)


async def test_no_commits_are_noted_for_a_run_that_is_over(s: RunScene) -> None:
    now = s.t.world.clock()
    run_id = await s.run()
    async with s.t.world.factory() as session, session.begin():
        target = await start_run(
            session, _system(), run_id, accepted_since=now, now=now
        )
        assert target is not None
        await end_run(session, _system(), run_id, RunEnd.TIMED_OUT, now=now)
        assert not await note_commits(
            session, _system(), target, head_sha="a" * 40, base_sha="b" * 40, now=now
        )
    assert (await s.row(run_id)).head_sha is None


async def test_a_blocked_event_replaces_nothing(s: RunScene) -> None:
    first = await s.run()
    blocked = await s.accept(defaults=QuotaDefaults(1, 1))
    assert blocked.status is ReviewRunStatus.QUOTA_BLOCKED
    assert await s.ended(first) == ("queued", None)


# --- What the database refuses --------------------------------------------------------

FORWARD = {
    "queued": {"running", "failed", "superseded", "not_reviewed"},
    "running": {"completed", "failed", "superseded", "not_reviewed"},
}


@pytest.mark.parametrize("before", list(ReviewRunStatus))
async def test_a_run_only_goes_forward(s: RunScene, before: ReviewRunStatus) -> None:
    def reason(status: ReviewRunStatus) -> str | None:
        return "too_old" if status.value in ("failed", "not_reviewed") else None

    for after in ReviewRunStatus:
        async with s.t.world.factory() as session:
            await session.begin()
            await session.execute(
                text(
                    "INSERT INTO review_runs (repository_id, installation_id, "
                    "delivery_id, pull_request_number, status, event_received_at, "
                    "authorized_consent_id, authorized_switch_on_number, end_reason) "
                    "SELECT id, installation_id, 'x', 1, :s, now(), 1, 1, :r "
                    "FROM repositories WHERE id = :id"
                ),
                {"s": before.value, "r": reason(before), "id": s.t.repo_a},
            )
            change = session.execute(
                text(
                    "UPDATE review_runs SET status = :s, end_reason = :r "
                    "WHERE delivery_id = 'x'"
                ),
                {"s": after.value, "r": reason(after)},
            )
            if after is before or after.value in FORWARD.get(before.value, ()):
                await change
            else:
                with pytest.raises(IntegrityError, match="only goes forward"):
                    await change
            await session.rollback()


@pytest.mark.parametrize("column", ["head_sha", "base_sha"])
@pytest.mark.parametrize("value", ["'other'", "NULL"])
async def test_the_reviewed_commits_are_final(
    s: RunScene, column: str, value: str
) -> None:
    await s.processor().process(await s.run())
    with pytest.raises(IntegrityError, match="commits are final"):
        await s.sql(f"UPDATE review_runs SET {column} = {value}")  # noqa: S608


@pytest.mark.parametrize(
    "change", ["status = 'failed'", "end_reason = 'too_old'"], ids=["none", "one"]
)
async def test_a_reason_exactly_when_there_was_no_review(
    s: RunScene, change: str
) -> None:
    await s.run()
    with pytest.raises(IntegrityError, match="no_review_has_a_reason"):
        await s.sql(f"UPDATE review_runs SET {change}")  # noqa: S608


def test_every_end_is_one_of_the_two_states() -> None:
    assert {end.status for end in RunEnd} == {
        ReviewRunStatus.FAILED,
        ReviewRunStatus.NOT_REVIEWED,
    }


async def test_only_the_system_works_on_runs(s: RunScene) -> None:
    user: Any = s.t.alice
    now = s.t.world.clock()
    async with s.t.world.factory() as session:
        target = await start_run(
            session, _system(), await s.run(), accepted_since=now, now=now
        )
        assert target is not None
        calls: list[Callable[[], Awaitable[Any]]] = [
            lambda: start_run(session, user, 1, accepted_since=now, now=now),
            lambda: note_commits(
                session, user, target, head_sha="a", base_sha="b", now=now
            ),
            lambda: was_reviewed(session, user, target, head_sha="a", base_sha="b"),
            lambda: end_run(session, user, 1, None, now=now),
            lambda: queued_runs(session, user, limit=1),
            lambda: end_overdue(
                session, user, queued_before=now, started_before=now, now=now
            ),
        ]
        for call in calls:
            with pytest.raises(TypeError, match="SystemContext"):
                await call()


def _system() -> Any:
    from support.runs import TEST

    return TEST


async def test_the_way_down_is_closed_once_it_would_lose_something(
    db_engine: AsyncEngine, db_schema: None, committing_sessions: SessionFactory
) -> None:
    scene = await run_scene(committing_sessions)
    scene.github.pulls = [pull(state="closed")]
    run_id = await scene.run()
    await scene.processor().process(run_id)

    with pytest.raises(IntegrityError, match="0014 has to stay"):
        await downgrade_test_database(db_engine, "0013")
    assert await scene.ended(run_id) == ("not_reviewed", "pull_request_closed")

    await scene.sql("DELETE FROM review_runs")
    await downgrade_test_database(db_engine, "0013")
    try:
        async with db_engine.connect() as connection:
            tables = await connection.run_sync(
                lambda sync: set(inspect(sync).get_table_names())
            )
        assert "pull_requests" not in tables
    finally:
        await upgrade_test_database(db_engine)
