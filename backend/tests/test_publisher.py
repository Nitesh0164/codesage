"""From a finished review to GitHub, without GitHub: what is sent, when and if."""

from typing import Any

import pytest
from sqlalchemy import text
from structlog.testing import capture_logs

from app.github.errors import (
    GitHubAppAuthenticationError,
    GitHubUnavailableError,
    InstallationAccessDeniedError,
    PermissionEndedError,
)
from app.github.reviews import (
    AlreadyShown,
    OwnCheck,
    OwnSummary,
    PublishUnknownError,
    check_scope,
    review_scope,
)
from app.github.tokens import InstallationToken
from app.models import RunEnd
from app.repositories.findings import NewFinding, add_findings
from app.repositories.run_processing import RunTarget
from app.review.findings import Category, Finding, Severity, Source
from app.review.render import SimulatedResultError
from app.services.publisher import Publisher, Reviewed
from app.services.run_processing import COMPLETED, TAKEN_OVER
from support.accounts import SessionFactory
from support.budget import (
    PeriodIds,
    insert_periods,
    insert_price,
    insert_reservation,
)
from support.runs import TEST, Hook, RunScene, pull, run_scene, sha

pytestmark = pytest.mark.db

LEAK = "leak-marker-90fe"


def _new(number: int) -> NewFinding:
    finding = Finding(
        path="app/one.py",
        line=number,
        end_line=number,
        severity=Severity.HIGH,
        category=Category.BUG,
        source=Source.MODEL,
        confidence=0.9,
        title=f"{LEAK} {number}",
        message="It fails.",
    )
    return NewFinding(finding, f"{number:064x}", "x = 1")


def _reviewed(*numbers: int, **changes: Any) -> Reviewed:
    values: dict[str, Any] = {
        "head_sha": sha("head"),
        "findings": tuple(_new(number) for number in numbers),
        "hidden": 0,
        "files_reviewed": 1,
        "files_left_out": 0,
        "files_skipped": 2,
        "complete": True,
        "commentable": {"app/one.py": frozenset(range(1, 100))},
    }
    return Reviewed(**(values | changes))


class StubReviews:
    """Stands in for ``GitHubReviews``."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.sent: dict[str, Any] = {}
        self.scopes: list[Any] = []
        self.errors: dict[str, Exception] = {}
        self.during: dict[str, Hook] = {}
        self.shown = AlreadyShown(frozenset(), complete=True)

    async def _call(
        self, name: str, token: InstallationToken, still_allowed: Hook, values: Any
    ) -> None:
        if not await still_allowed():
            raise PermissionEndedError
        self.calls.append(name)
        self.scopes.append(token.scope)
        self.sent[name] = values
        if name in self.during:
            await self.during[name]()
        if name in self.errors:
            raise self.errors[name]

    async def create_check(
        self, token: Any, *, still_allowed: Hook, **values: Any
    ) -> OwnCheck:
        await self._call("check", token, still_allowed, values)
        return OwnCheck(check_run_id=5, app_id=77)

    async def put_summary(
        self, token: Any, *, still_allowed: Hook, **values: Any
    ) -> OwnSummary:
        await self._call("summary", token, still_allowed, values)
        return OwnSummary(comment_id=6, bot_user_id=88)

    async def shown_fingerprints(
        self, token: Any, *, still_allowed: Hook, **values: Any
    ) -> AlreadyShown:
        await self._call("shown", token, still_allowed, values)
        return self.shown

    async def create_review(
        self, token: Any, *, still_allowed: Hook, **values: Any
    ) -> None:
        await self._call("review", token, still_allowed, values)


ALL = ["check", "summary", "shown", "review"]


class Scene:
    def __init__(self, runs: RunScene) -> None:
        self.runs = runs
        self.github = StubReviews()
        self.answered = True
        self.reviewed = _reviewed(1, 2)
        self._books: tuple[int, PeriodIds] | None = None

    async def process(self, run_id: int) -> str:
        publisher: Any = Publisher(
            self.runs.t.world.factory,
            auth=self.runs.auth,  # type: ignore[arg-type]
            reviews=self.github,  # type: ignore[arg-type]
        )

        async def review() -> None:
            await self.entry(run_id, simulated=not self.answered)
            await self._store(run_id)

        self.runs.reviewer.answer = self.reviewed
        self.runs.reviewer.during = review
        return await self.runs.processor(publisher=publisher).process(run_id)

    async def _store(self, run_id: int) -> None:
        async with self.runs.t.world.factory() as session, session.begin():
            await add_findings(session, TEST, run_id, self.reviewed.findings)

    async def entry(self, run_id: int, *, simulated: bool) -> None:
        """One call to a model, as the ledger knows it."""
        async with self.runs.t.world.factory() as session, session.begin():
            reservation = None
            if not simulated:
                if self._books is None:
                    price = await insert_price(session)
                    self._books = (price, await insert_periods(session))
                reservation = await insert_reservation(session, *self._books)
            await session.execute(
                text(
                    "INSERT INTO usage_ledger (reservation_id, repository_id,"
                    " review_run_id, provider, model, task, reasoning_effort,"
                    " outcome, duration_ms) VALUES (:reservation, :repository, :run,"
                    " :provider, 'm', 'review', 'low', 'answered', 1)"
                ),
                {
                    "reservation": reservation,
                    "repository": self.runs.t.repo_a,
                    "run": run_id,
                    "provider": "fake" if simulated else "openai",
                },
            )


@pytest.fixture
async def s(session_factory: SessionFactory) -> Scene:
    runs = await run_scene(session_factory)
    runs.github.add("app/one.py", "def one():\n    return 1\n")
    return Scene(runs)


async def test_the_check_the_summary_and_the_comments(s: Scene) -> None:
    run_id = await s.runs.run()
    with capture_logs() as logs:
        assert await s.process(run_id) == COMPLETED

    assert s.github.calls == ALL
    # Each with the least that it needs, and for this repository only.
    assert s.github.scopes == [check_scope(701), *[review_scope(701)] * 3]
    assert s.github.sent["check"]["commit_sha"] == sha("head")
    assert s.github.sent["summary"]["app_id"] == 77
    assert s.github.sent["shown"]["bot_user_id"] == 88
    review = s.github.sent["review"]["review"]
    assert [comment.line for comment in review.comments] == [1, 2]
    assert s.github.sent["review"]["number"] == 7
    assert LEAK not in str(logs)
    (line,) = [line for line in logs if line["event"] == "review_published"]
    assert (line["findings"], line["comments"]) == (2, 2)


async def test_nothing_simulated_gets_out(s: Scene) -> None:
    s.answered = False
    run_id = await s.runs.run()
    assert await s.process(run_id) == RunEnd.INTERNAL_ERROR
    assert s.github.calls == []


async def test_one_simulated_answer_among_real_ones_is_enough(s: Scene) -> None:
    run_id = await s.runs.run()
    await s.entry(run_id, simulated=True)
    assert await s.process(run_id) == RunEnd.INTERNAL_ERROR
    assert s.github.calls == []


async def test_without_any_answer_nothing_is_published(s: Scene) -> None:
    publisher: Any = Publisher(
        s.runs.t.world.factory,
        auth=s.runs.auth,  # type: ignore[arg-type]
        reviews=s.github,  # type: ignore[arg-type]
    )

    async def yes() -> bool:
        return True

    target = RunTarget(1, s.runs.t.repo_a, 1, 701, 1, 7)
    with pytest.raises(SimulatedResultError):
        await publisher.publish(target, _reviewed(1), yes)
    assert s.github.calls == []


@pytest.mark.parametrize("step", ALL[:-1])
async def test_a_withdrawal_stops_it_between_two_requests(s: Scene, step: str) -> None:
    s.github.during[step] = s.runs.withdraw
    run_id = await s.runs.run()
    assert await s.process(run_id) == RunEnd.NOT_AUTHORIZED
    assert s.github.calls == ALL[: ALL.index(step) + 1]


async def test_a_newer_push_stops_it_as_well(s: Scene) -> None:
    async def push() -> None:
        await s.runs.accept()

    s.github.during["check"] = push
    assert await s.process(await s.runs.run()) == TAKEN_OVER
    assert s.github.calls == ["check"]


@pytest.mark.parametrize("step", ALL)
@pytest.mark.parametrize(
    "error",
    [
        GitHubUnavailableError("timeout"),
        PublishUnknownError("timeout"),
        InstallationAccessDeniedError(1, 403),
        GitHubAppAuthenticationError(),
    ],
)
async def test_what_github_does_not_take_is_said_and_not_tried_again(
    s: Scene, step: str, error: Exception
) -> None:
    s.github.errors[step] = error
    run_id = await s.runs.run()
    assert await s.process(run_id) == RunEnd.NOT_PUBLISHED
    assert await s.runs.ended(run_id) == ("failed", "not_published")
    assert s.github.calls == ALL[: ALL.index(step) + 1]
    wrong_token = isinstance(error, GitHubAppAuthenticationError)
    assert bool(s.runs.auth.invalidated) is wrong_token


async def test_a_line_github_refuses_leaves_the_summary(s: Scene) -> None:
    s.github.errors["review"] = InstallationAccessDeniedError(1, 422)
    with capture_logs() as logs:
        assert await s.process(await s.runs.run()) == COMPLETED
    assert "review_comments_refused" in {line["event"] for line in logs}
    (line,) = [line for line in logs if line["event"] == "review_published"]
    assert line["comments"] == 0


async def test_the_same_is_not_said_twice(s: Scene) -> None:
    assert await s.process(await s.runs.run()) == COMPLETED
    s.github.calls.clear()
    s.runs.github.pulls = [pull("newer")]
    s.reviewed = _reviewed(1, 2, 3, head_sha=sha("newer"))
    assert await s.process(await s.runs.run()) == COMPLETED
    review = s.github.sent["review"]["review"]
    assert [comment.line for comment in review.comments] == [3]
    # The summary still names all three.
    assert s.github.sent["summary"]["body"].count(LEAK) == 3


async def test_what_github_shows_already_counts_too(s: Scene) -> None:
    """After a review that was published, but whose run did not end well."""
    s.github.shown = AlreadyShown(frozenset({f"{1:064x}", f"{2:064x}"}), complete=False)
    assert await s.process(await s.runs.run()) == COMPLETED
    assert s.github.calls == ALL[:-1]


async def test_an_incomplete_review_says_so(s: Scene) -> None:
    s.reviewed = _reviewed(complete=False)
    assert await s.process(await s.runs.run()) == COMPLETED
    assert "not complete" in s.github.sent["summary"]["body"]
    assert s.github.sent["check"]["result"].conclusion == "neutral"
    assert s.github.calls == ALL[:-1]
