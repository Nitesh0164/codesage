"""A review that somebody asks for again: service, route and PostgreSQL.

installation 4242: repositories 701, 702     installation 5151: 703
ALICE: 701 admin, 702 read                   BOB: 703 write
"""

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import func, select, text
from structlog.testing import capture_logs

from app.core.config import Settings
from app.core.errors import (
    ConflictError,
    ConsentRequiredError,
    NotFoundError,
)
from app.github.errors import GitHubUnavailableError
from app.main import create_app
from app.models import Base
from app.repositories import rerun as queries
from app.services.consents import RequestRecord
from app.services.rerun import (
    NotRepeatableError,
    QuotaUsedUpError,
    Repeated,
    RerunService,
    ReviewsOffError,
)
from app.services.review_quota import QuotaDefaults
from app.services.sessions import SignedInUser
from support.access import MAX_AGE
from support.accounts import SessionFactory
from support.authz import NO_SUCH_ID, Api, build_api
from support.installations import REPO_A
from support.runs import PLENTY, RunScene, run_scene

pytestmark = pytest.mark.db

SettingsFactory = Callable[..., Settings]
CODE = "def one():\n    return 1\n"
ROUTE = "/api/v1/repos/{repo_id}/runs/{run_id}/rerun"
REQUEST = RequestRecord(method="POST", route=ROUTE, request_id="request-0001")


class Queue:
    def __init__(self, error: Exception | None = None) -> None:
        self.runs: list[int] = []
        self._error = error

    async def put(self, run_id: int) -> bool:
        self.runs.append(run_id)
        if self._error is not None:
            raise self._error
        return True


class Scene:
    def __init__(self, runs: RunScene) -> None:
        self.runs = runs
        self.queue = Queue()
        runs.github.add("app/one.py", CODE)

    async def fail(self, run_id: int) -> None:
        """GitHub does not answer."""

        async def down() -> None:
            raise GitHubUnavailableError("x")

        self.runs.github.during["pull"] = down
        await self.runs.processor().process(run_id)
        del self.runs.github.during["pull"]
        assert (await self.runs.ended(run_id))[0] == "failed"

    async def failed(self) -> int:
        run_id = await self.runs.run()
        await self.fail(run_id)
        return run_id

    def service(self, quota: QuotaDefaults = PLENTY, **changes: Any) -> RerunService:
        values: dict[str, Any] = {
            "max_age": MAX_AGE,
            "text_version": "v1",
            "quota": quota,
            "enqueue": self.queue.put,
            "clock": self.runs.t.world.clock,
        }
        return RerunService(self.runs.t.world.factory, **(values | changes))

    async def rerun(
        self,
        run_id: int,
        *,
        user: SignedInUser | None = None,
        repo: int | None = None,
        **changes: Any,
    ) -> Repeated:
        self.runs.t.world.clock.advance(seconds=1)
        return await self.service(**changes).rerun(
            user or self.runs.t.alice,
            repo or self.runs.t.repo_a,
            run_id,
            request=REQUEST,
        )

    async def count(self, table: str) -> int:
        async with self.runs.t.world.factory() as session:
            counted = select(func.count()).select_from(Base.metadata.tables[table])
            return int((await session.execute(counted)).scalar_one())

    async def refused(self, kind: type[Exception], run_id: int, **values: Any) -> None:
        before = await self.count("review_runs")
        with pytest.raises(kind) as raised:
            await self.rerun(run_id, **values)
        assert type(raised.value) is kind
        # Nothing stays behind.
        assert await self.count("review_runs") == before
        assert await self.count("audit_log") == 0
        assert self.queue.runs == []


@pytest.fixture
async def s(session_factory: SessionFactory) -> Scene:
    return Scene(await run_scene(session_factory))


@pytest.fixture
async def live(committing_sessions: SessionFactory) -> Scene:
    return Scene(await run_scene(committing_sessions))


# --- A new run ------------------------------------------------------------------------


async def test_a_failed_review_is_done_again_as_a_new_run(s: Scene) -> None:
    old = await s.failed()

    repeated = await s.rerun(old)

    assert repeated.created and repeated.run_id > old
    assert s.queue.runs == [repeated.run_id]
    row = await s.runs.row(repeated.run_id)
    before = await s.runs.row(old)
    assert (row.status, row.pull_request_number) == ("queued", 7)
    assert (row.repository_id, row.installation_id) == (
        before.repository_id,
        before.installation_id,
    )
    # The old one stays as it was, and the new one is reviewed like any other.
    assert await s.runs.ended(old) == ("failed", "github_unavailable")
    assert await s.runs.processor().process(repeated.run_id) == "completed"


async def test_it_is_written_down_who_asked(s: Scene) -> None:
    await s.rerun(await s.failed())
    async with s.runs.t.world.factory() as session:
        (row,) = (await session.execute(text("SELECT * FROM audit_log"))).all()
    assert (row.action, row.method, row.route) == (
        "repository.review.rerun",
        "POST",
        ROUTE,
    )
    assert (row.actor_user_id, row.target_id) == (
        s.runs.t.alice.user_id,
        s.runs.t.repo_a,
    )


async def test_a_review_that_left_files_out_may_be_repeated(s: Scene) -> None:
    run_id = await s.runs.run()

    async def leave_one_out() -> None:
        # As the real reviewer does.
        await s.runs.sql(
            "UPDATE review_runs SET files_reviewed = 1, files_left_out = 1 "
            "WHERE id = :id",
            id=run_id,
        )

    s.runs.reviewer.during = leave_one_out
    assert await s.runs.processor().process(run_id) == "completed"
    s.runs.reviewer.during = None
    repeated = await s.rerun(run_id)
    # The same commits, and still reviewed.
    assert await s.runs.processor().process(repeated.run_id) == "completed"
    assert len(s.runs.publisher.published) == 2


async def test_the_new_one_can_be_repeated_as_well(s: Scene) -> None:
    first = await s.rerun(await s.failed())
    await s.fail(first.run_id)
    second = await s.rerun(first.run_id)
    assert second.created and second.run_id > first.run_id


async def test_two_clicks_are_one_run(s: Scene) -> None:
    old = await s.failed()
    first = await s.rerun(old)
    second = await s.rerun(old)
    assert (second.run_id, second.created) == (first.run_id, False)
    assert s.queue.runs == [first.run_id]
    assert await s.count("audit_log") == 1


async def test_two_clicks_at_the_same_moment_are_one_run(live: Scene) -> None:
    old = await live.failed()
    results = await asyncio.gather(*(live.rerun(old) for _ in range(4)))
    assert len({one.run_id for one in results}) == 1
    assert sorted(one.created for one in results) == [False, False, False, True]
    assert await live.count("review_runs") == 2


async def test_a_queue_that_is_down_loses_nothing(s: Scene) -> None:
    s.queue = Queue(ConnectionError("leak-marker"))
    with capture_logs() as logs:
        repeated = await s.rerun(await s.failed())
    # The sweep finds it.
    assert (await s.runs.ended(repeated.run_id))[0] == "queued"
    assert "rerun_not_queued" in [line["event"] for line in logs]
    assert "leak-marker" not in str(logs)


# --- Refused ------------------------------------------------------------------------


async def test_a_good_review_is_not_repeated(s: Scene) -> None:
    run_id = await s.runs.run()
    await s.refused(NotRepeatableError, run_id)
    assert await s.runs.processor().process(run_id) == "completed"
    await s.refused(NotRepeatableError, run_id)


async def test_only_the_newest_of_its_pull_request(s: Scene) -> None:
    old = await s.failed()
    # Another pull request does not matter.
    await s.runs.run(number=8)
    assert (await s.rerun(old)).created


async def test_after_a_newer_event_the_old_one_is_over(s: Scene) -> None:
    old = await s.failed()
    await s.runs.run()
    await s.refused(NotRepeatableError, old)


async def test_consent_and_switch_are_those_of_now(s: Scene) -> None:
    old = await s.failed()
    await s.runs.sql("UPDATE repositories SET reviews_enabled = false")
    await s.refused(ReviewsOffError, old)
    await s.runs.withdraw()
    await s.refused(ConsentRequiredError, old)


async def test_a_new_consent_text_needs_a_new_consent(s: Scene) -> None:
    await s.refused(ConsentRequiredError, await s.failed(), text_version="v2")


async def test_consent_given_again_is_enough(s: Scene) -> None:
    old = await s.failed()
    await s.runs.withdraw()
    s.runs.t.world.clock.advance(seconds=1)
    consent = s.runs.t.world.consent()
    await consent.give(s.runs.t.alice, s.runs.t.repo_a, accepted_version="v1")
    await consent.enable_reviews(s.runs.t.alice, s.runs.t.repo_a)
    assert (await s.rerun(old)).created


async def test_a_used_up_quota_blocks_nothing_for_later(s: Scene) -> None:
    old = await s.failed()
    await s.refused(QuotaUsedUpError, old, quota=QuotaDefaults(1, 1))
    assert (await s.rerun(old)).created


async def test_nobody_waits_for_who_changes_the_repository(live: Scene) -> None:
    old = await live.failed()
    for table in ("repositories", "installations"):
        async with live.runs.t.world.factory() as other, other.begin():
            await other.execute(
                select(Base.metadata.tables[table].c.id).with_for_update()
            )
            await asyncio.wait_for(live.refused(ConflictError, old), 10)
    assert (await live.rerun(old)).created


async def test_who_may_not_write_finds_nothing(s: Scene) -> None:
    t = s.runs.t
    old = await s.failed()
    await s.refused(NotFoundError, old, user=t.bob)
    await s.refused(NotFoundError, NO_SUCH_ID)
    # A run of another repository, asked for through one's own.
    await s.refused(NotFoundError, old, user=t.bob, repo=t.repo_c)
    await t.world.sync(t.alice, i4242={REPO_A: "read"})
    await s.refused(NotFoundError, old)
    await t.world.sync(t.alice, i4242={REPO_A: "write"})
    assert (await s.rerun(old)).created


async def test_access_that_is_too_old_is_none(s: Scene) -> None:
    old = await s.failed()
    s.runs.t.world.clock.advance(seconds=MAX_AGE.total_seconds() + 1)
    await s.refused(NotFoundError, old)


async def test_only_the_system_and_a_grant(s: Scene) -> None:
    wrong: Any = None
    async with s.runs.t.world.factory() as session:
        with pytest.raises(TypeError):
            await queries.hold_place(session, wrong, 1)
        with pytest.raises(TypeError):
            await queries.is_newest(session, wrong, 1)
        with pytest.raises(TypeError):
            await queries.event_of_now(
                session, wrong, wrong, current_version="v1", now=wrong
            )


# --- Over HTTP ----------------------------------------------------------------------


@pytest.fixture
def api(make_settings: SettingsFactory, s: Scene) -> Api:
    return build_api(create_app(make_settings()), s.runs.t.world)


async def _post(api: Api, s: Scene, run_id: int, *, proof: bool = True) -> Any:
    alice = s.runs.t.alice
    async with api.browser(alice) as browser:
        return await browser.post(
            f"/api/v1/repos/{s.runs.t.repo_a}/runs/{run_id}/rerun",
            headers=api.csrf(alice) if proof else {},
        )


async def test_the_answer_names_the_new_run(api: Api, s: Scene) -> None:
    old = await s.failed()
    answer = await _post(api, s, old)
    assert answer.status_code == 202, answer.text
    assert answer.headers["cache-control"] == "no-store"
    new = answer.json()["run_id"]
    assert new > old
    assert (await _post(api, s, old)).json() == {"run_id": new}
    assert api.app.state.job_queue.review_runs == [new]


async def test_without_the_csrf_header_nothing_happens(api: Api, s: Scene) -> None:
    old = await s.failed()
    assert (await _post(api, s, old, proof=False)).status_code == 403
    assert await s.count("review_runs") == 1


async def test_a_refusal_says_why(api: Api, s: Scene) -> None:
    old = await s.failed()
    await s.runs.run()
    answer = await _post(api, s, old)
    assert (answer.status_code, answer.json()["error"]["code"]) == (
        409,
        "run_not_repeatable",
    )
    assert (await _post(api, s, NO_SUCH_ID)).status_code == 404
