"""A repository becomes public, and its code is not run any more (migration 0019).

What our database says about "private" can be old. So three things are tested: GitHub is
asked before a run, the ``repository`` event is stored, and neither needs the other.

On PostgreSQL. GitHub and Docker are stand-ins.
"""

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from structlog.testing import capture_logs

from app.github.errors import (
    GitHubAppAuthenticationError,
    GitHubUnavailableError,
    InstallationAccessDeniedError,
)
from app.github.pulls import Visibility
from app.repositories.context import SystemContext, UserContext
from app.repositories.installations import EventClock, set_visibility
from app.repositories.system_audit import add_system_entry
from app.services import sandbox_runs
from app.services.installations import SyncResult
from app.services.sandbox_runs import DONE, NOT_ALLOWED
from support.accounts import SessionFactory
from support.database import downgrade_test_database, upgrade_test_database
from support.github import NOW
from support.installations import (
    INSTALLATION_ID,
    OTHER_INSTALLATION_ID,
    REPO_A,
    REPO_B,
    REPO_NAME_MARKER,
    RecordingTokenCache,
    TransactionalSync,
    at,
    envelope,
    installation_payload,
    repositories_payload,
    repository_rows,
    snapshot,
    switch_on,
)
from support.sandbox import Plan
from test_sandbox_runs import PASSES, Scene, _scene

pytestmark = pytest.mark.db

TEST = SystemContext("visibility_tests")
PRIVATE, PUBLIC, INTERNAL = Visibility.PRIVATE, Visibility.PUBLIC, Visibility.INTERNAL


# --- Before a run, GitHub is asked ----------------------------------------------------


@pytest.fixture
async def s(
    session_factory: SessionFactory, tmp_path: Path, make_settings: Any
) -> Scene:
    return await _scene(session_factory, tmp_path, make_settings)


async def _row(s: Scene) -> tuple[bool, bool]:
    async with s.s.t.world.factory() as session:
        found = await session.execute(
            text("SELECT private, sandbox_approved FROM repositories WHERE id = :id"),
            {"id": s.s.t.repo_a},
        )
        private, approved = found.one()
        return private, approved


async def _records(factory: SessionFactory) -> list[Any]:
    async with factory() as session:
        found = await session.execute(text("SELECT * FROM audit_log ORDER BY id"))
        return list(found)


async def test_public_at_github_and_private_here_runs_nothing(s: Scene) -> None:
    """The event got lost: our row says private and approved."""
    run_id = await s.finished()
    s.s.github.seen_as = [PUBLIC]
    assert await _row(s) == (True, True)
    assert await s.runs().next_waiting() == run_id

    assert await s.runs().execute(run_id) == NOT_ALLOWED

    assert s.engine.specs == [] and await s.rows() == []
    # Not one file was read either.
    assert s.s.github.calls == ["token", "visibility"]
    assert await _row(s) == (False, False)
    [record] = await _records(s.s.t.world.factory)
    assert (record.action, record.target_id, record.request_id) == (
        "system.repository.became_public",
        s.s.t.repo_a,
        f"review_run-{run_id}",
    )
    assert (record.actor_user_id, record.actor_github_user_id) == (0, 0)
    assert (record.method, record.route) == ("SYSTEM", "sandbox_runs")
    assert (record.old_value, record.new_value) == ("on", "off")
    # And nobody asks again.
    assert await s.runs().next_waiting() is None


async def test_private_is_asked_twice_and_runs(s: Scene) -> None:
    run_id = await s.finished()
    s.engine.plans = [PASSES]
    order: list[str] = []

    async def asked() -> None:
        order.append("github")

    async def created() -> None:
        order.append("container")

    s.s.github.during["visibility"] = asked
    s.engine.pauses["create"] = created
    assert await s.runs().execute(run_id) == DONE
    assert order == ["github", "github", "container"]
    assert await _row(s) == (True, True)
    assert await _records(s.s.t.world.factory) == []


async def test_it_becomes_public_between_the_two_questions(s: Scene) -> None:
    run_id = await s.finished()
    s.s.github.seen_as = [PRIVATE, PUBLIC]

    assert await s.runs().execute(run_id) == NOT_ALLOWED

    assert s.engine.specs == [] and s.model.requests == []
    assert await s.ends() == [(1, "discarded", "not_allowed")]
    assert await _row(s) == (False, False)
    assert len(await _records(s.s.t.world.factory)) == 1
    assert s.nothing_is_left()


async def test_packages_hold_no_code_and_come_before_the_second_question(
    s: Scene,
) -> None:
    s.s.github.texts["requirements.txt"] = "left-pad==1.0\n"
    run_id = await s.finished()
    s.engine.plans = [Plan(0, wheels=("left_pad-1.0-py3-none-any.whl",))]
    s.s.github.seen_as = [PRIVATE, PUBLIC]

    assert await s.runs().execute(run_id) == NOT_ALLOWED

    [spec] = s.engine.specs
    assert all(mount.target not in ("/src", "/tests") for mount in spec.mounts)


NO_ANSWERS = [
    INTERNAL,
    GitHubUnavailableError("timeout"),
    InstallationAccessDeniedError(1, 404),
    OSError(REPO_NAME_MARKER),
]


@pytest.mark.parametrize("answer", NO_ANSWERS, ids=lambda one: str(type(one).__name__))
@pytest.mark.parametrize("before", [[], [PRIVATE]], ids=["first", "second"])
async def test_without_a_clear_yes_nothing_runs(
    s: Scene, before: list[Any], answer: Any
) -> None:
    run_id = await s.finished()
    s.s.github.seen_as = [*before, answer]
    with capture_logs() as logs:
        await s.runs().execute(run_id)
    assert s.engine.specs == []
    # It is over: it would stand before all the others otherwise.
    assert await s.ends() == [(1, "discarded", "not_allowed")]
    assert await s.runs().next_waiting() is None
    # Nobody said "public", so the approval stays.
    assert await _row(s) == (True, True)
    assert REPO_NAME_MARKER not in str(logs)


async def test_a_first_question_without_an_answer_is_enough(s: Scene) -> None:
    """Not run because the second one would have been answered."""
    run_id = await s.finished()
    s.s.github.seen_as = [GitHubUnavailableError("timeout"), PRIVATE]
    assert await s.runs().execute(run_id) == NOT_ALLOWED
    assert s.engine.specs == []
    assert s.s.github.calls == ["token", "visibility"]


async def test_no_answer_in_time_is_no_answer(
    s: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox_runs, "VISIBILITY_TIMEOUT", timedelta(seconds=0.05))
    run_id = await s.finished()
    s.s.github.during["visibility"] = lambda: asyncio.sleep(30)
    assert await s.runs().execute(run_id) == NOT_ALLOWED
    assert s.engine.specs == []


async def test_a_dead_token_is_forgotten(s: Scene) -> None:
    run_id = await s.finished()
    s.s.github.seen_as = [GitHubAppAuthenticationError("no")]
    await s.runs().execute(run_id)
    assert len(s.s.auth.invalidated) == 1


async def test_consent_ends_while_github_is_asked(s: Scene) -> None:
    run_id = await s.finished()
    s.s.github.during["visibility"] = s.s.withdraw
    assert await s.runs().execute(run_id) == NOT_ALLOWED
    # Not even taken.
    assert await s.rows() == [] and s.engine.specs == []


async def test_public_counts_even_if_it_cannot_be_stored(
    s: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: Any, **__: Any) -> bool:
        raise OSError(REPO_NAME_MARKER)

    monkeypatch.setattr(sandbox_runs, "record_public", broken)
    run_id = await s.finished()
    s.s.github.seen_as = [PUBLIC]
    with capture_logs() as logs:
        assert await s.runs().execute(run_id) == NOT_ALLOWED
    assert s.engine.specs == []
    assert "sandbox_approval_not_ended" in str(logs)
    assert REPO_NAME_MARKER not in str(logs)


# --- The event ------------------------------------------------------------------------


class Events(TransactionalSync):
    async def say(
        self,
        action: str,
        t: float,
        *,
        received: float | None = None,
        repository: int = REPO_A,
        installation: int = INSTALLATION_ID,
        **changes: Any,
    ) -> SyncResult:
        payload = {
            "action": action,
            "installation": {"id": installation},
            "repository": {
                "id": repository,
                "private": action == "privatized",
                "updated_at": at(t).isoformat(),
                "full_name": REPO_NAME_MARKER,
            }
            | changes,
        }
        label = envelope(
            "repository",
            action,
            at(t if received is None else received),
            installation_id=installation,
        )
        async with self._sessions() as session, session.begin():
            return await self.service.on_repository(session, label, payload)


@pytest.fixture
async def events(session_factory: SessionFactory) -> Events:
    """Repository 701: private, reviewed and approved since minute 1."""
    service = Events(session_factory, RecordingTokenCache(), clock=lambda: at(600))
    await service.on_installation(
        envelope("installation", "created", at(1)),
        installation_payload("created", at(1), (REPO_A, REPO_B)),
    )
    await switch_on(session_factory, REPO_A)
    await switch_on(session_factory, REPO_B)
    return service


async def _state(factory: SessionFactory, repository: int = REPO_A) -> tuple[bool, ...]:
    row = (await repository_rows(factory))[repository]
    return row.private, row.sandbox_approved


async def _approve(factory: SessionFactory) -> None:
    async with factory() as session, session.begin():
        await session.execute(text("UPDATE repositories SET sandbox_approved = true"))


async def test_publicized_ends_the_approval(
    events: Events, session_factory: SessionFactory
) -> None:
    with capture_logs() as logs:
        assert await events.say("publicized", 2) is SyncResult.APPLIED

    row = (await repository_rows(session_factory))[REPO_A]
    assert (row.private, row.sandbox_approved) == (False, False)
    # The reviews go on: that is another consent.
    assert row.reviews_enabled
    assert await _state(session_factory, REPO_B) == (True, True)
    [record] = await _records(session_factory)
    assert record.route == "github_webhook"
    assert record.request_id.startswith("delivery-")
    assert (record.old_value, record.new_value) == ("on", "off")
    assert REPO_NAME_MARKER not in str(logs)

    # Delivered again: nothing, and no second record.
    before = await snapshot(session_factory)
    assert await events.say("publicized", 2) is SyncResult.STALE
    assert await snapshot(session_factory) == before
    assert len(await _records(session_factory)) == 1


async def test_public_again_is_only_a_newer_date(
    events: Events, session_factory: SessionFactory
) -> None:
    await events.say("publicized", 2)
    assert await events.say("publicized", 4) is SyncResult.APPLIED
    # So this one is old now, and nothing was recorded twice.
    assert await events.say("privatized", 3, received=5) is SyncResult.STALE
    assert await _state(session_factory) == (False, False)
    assert len(await _records(session_factory)) == 1


async def test_privatized_gives_no_approval_back(
    events: Events, session_factory: SessionFactory
) -> None:
    await events.say("publicized", 2)
    assert await events.say("privatized", 3) is SyncResult.APPLIED
    assert await _state(session_factory) == (True, False)
    assert len(await _records(session_factory)) == 1


async def test_an_older_privatized_that_comes_last_restores_nothing(
    events: Events, session_factory: SessionFactory
) -> None:
    await events.say("publicized", 5, received=6)
    # By GitHub's time, although it was received later.
    assert await events.say("privatized", 4, received=7) is SyncResult.STALE
    # And by ours, if GitHub's is the same.
    assert await events.say("privatized", 5, received=5.5) is SyncResult.STALE
    assert await events.say("privatized", 5, received=6) is SyncResult.STALE
    assert await _state(session_factory) == (False, False)


async def test_a_late_publicized_still_ends_the_approval(
    events: Events, session_factory: SessionFactory
) -> None:
    await events.say("privatized", 5)
    await _approve(session_factory)
    assert await events.say("publicized", 4, received=6) is SyncResult.APPLIED
    # It is private again. But in between everybody could read it.
    assert await _state(session_factory) == (True, False)
    [record] = await _records(session_factory)
    assert (record.old_value, record.new_value) == ("on", "off")


async def test_an_old_added_event_does_not_make_it_private(
    events: Events, session_factory: SessionFactory
) -> None:
    await events.say("publicized", 10)

    async def added(t: float, received: float) -> None:
        await events.on_installation_repositories(
            envelope("installation_repositories", "added", at(received)),
            repositories_payload("added", at(t), REPO_A),
        )

    await added(5, 5)
    assert await _state(session_factory) == (False, False)
    # A newer one knows better.
    await added(20, 20)
    assert await _state(session_factory) == (True, False)
    # And then the first one is old.
    assert await events.say("publicized", 15, received=15) is SyncResult.STALE
    assert await _state(session_factory) == (True, False)


@pytest.mark.parametrize(
    "other", [{"installation": OTHER_INSTALLATION_ID}, {"repository": 999}]
)
async def test_it_needs_the_right_installation_and_repository(
    events: Events, session_factory: SessionFactory, other: dict[str, int]
) -> None:
    await events.on_installation(
        envelope(
            "installation", "created", at(1), installation_id=OTHER_INSTALLATION_ID
        ),
        installation_payload(
            "created", at(1), (), installation_id=OTHER_INSTALLATION_ID
        ),
    )
    before = await snapshot(session_factory)
    assert await events.say("publicized", 2, **other) is SyncResult.STALE
    assert await snapshot(session_factory) == before
    assert await _records(session_factory) == []


@pytest.mark.parametrize(
    ("action", "changes", "result"),
    [
        ("renamed", {}, SyncResult.IGNORED_ACTION),
        ("deleted", {}, SyncResult.IGNORED_ACTION),
        ("publicized", {"private": True}, SyncResult.INVALID_PAYLOAD),
        ("privatized", {"private": False}, SyncResult.INVALID_PAYLOAD),
        ("publicized", {"private": "no"}, SyncResult.INVALID_PAYLOAD),
        ("publicized", {"id": REPO_NAME_MARKER}, SyncResult.INVALID_PAYLOAD),
        ("publicized", {"updated_at": None}, SyncResult.INVALID_PAYLOAD),
    ],
)
async def test_anything_else_changes_nothing(
    events: Events,
    session_factory: SessionFactory,
    action: str,
    changes: dict[str, Any],
    result: SyncResult,
) -> None:
    before = await snapshot(session_factory)
    with capture_logs() as logs:
        assert await events.say(action, 2, **changes) is result
    assert await snapshot(session_factory) == before
    assert REPO_NAME_MARKER not in str(logs)


async def test_the_event_waits_for_an_approval_that_is_being_given(
    committing_sessions: SessionFactory,
) -> None:
    service = Events(committing_sessions, RecordingTokenCache(), clock=lambda: at(600))
    await service.on_installation(
        envelope("installation", "created", at(1)),
        installation_payload("created", at(1), (REPO_A,)),
    )
    async with committing_sessions() as session, session.begin():
        await session.execute(text("UPDATE repositories SET sandbox_approved = true"))
        saying = asyncio.create_task(service.say("publicized", 2))
        done, _ = await asyncio.wait({saying}, timeout=0.3)
        assert not done
    assert await asyncio.wait_for(saying, 10) is SyncResult.APPLIED
    assert await _state(committing_sessions) == (False, False)


# --- Who may, and the migration -------------------------------------------------------


@pytest.mark.parametrize("ctx", [None, 7, "system", UserContext(7)])
async def test_it_is_for_the_system_only(ctx: Any) -> None:
    clock = EventClock(NOW, NOW)
    with pytest.raises(TypeError, match="SystemContext"):
        await set_visibility(
            None,  # type: ignore[arg-type]
            ctx,
            github_installation_id=1,
            github_repository_id=1,
            private=False,
            clock=clock,
        )
    with pytest.raises(TypeError, match="SystemContext"):
        await _entry(ctx)


async def _entry(ctx: Any, action: str = "system.repository.became_public") -> int:
    now: datetime = NOW
    return await add_system_entry(
        None,  # type: ignore[arg-type]
        ctx,
        action=action,
        repository_id=1,
        reference="x",
        now=now,
        old_value="on",
        new_value="off",
    )


async def test_the_system_records_nothing_else() -> None:
    with pytest.raises(ValueError, match="by itself"):
        await _entry(TEST, "admin.sandbox_approval.changed")


def test_it_is_recorded_in_one_place_only() -> None:
    source = Path(sandbox_runs.__file__).parents[1]
    callers = {
        path.relative_to(source).as_posix()
        for path in source.rglob("*.py")
        if "add_system_entry(" in path.read_text("utf-8")
    }
    assert callers == {"repositories/system_audit.py", "services/visibility.py"}


async def test_the_clock_is_complete(
    events: Events, session_factory: SessionFactory
) -> None:
    with pytest.raises(IntegrityError, match="visibility_clock_is_complete"):
        async with session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE repositories SET visibility_github_at = now()")
            )


async def test_the_migration_goes_down_and_up(
    db_engine: AsyncEngine, committing_sessions: SessionFactory
) -> None:
    async def columns() -> set[str]:
        async with db_engine.connect() as connection:
            found = await connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'repositories'"
                )
            )
            return set(found.scalars())

    new = {"visibility_github_at", "visibility_received_at"}
    before = await columns()
    assert new < before
    try:
        await downgrade_test_database(db_engine, "0018")
        assert await columns() == before - new
    finally:
        await upgrade_test_database(db_engine)
    assert await columns() == before
