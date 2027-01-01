"""The two stages of the client: a review under way, and its tests after it is over.

The gate of the budget, the settler and the database are the real ones.
"""

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from app.llm.client import RunStage
from app.llm.types import LlmAnswer, LlmRefusal
from app.models import LlmTask
from app.repositories import review_runs
from app.repositories.context import UserContext
from app.repositories.review_runs import may_process_run, may_run_tests
from support.accounts import SessionFactory
from support.llm import LlmWorld, SettingsFactory, answering, llm_world
from support.runs import TEST

pytestmark = pytest.mark.db


@pytest.fixture
async def world(
    committing_sessions: SessionFactory, make_settings: SettingsFactory
) -> LlmWorld:
    world = await llm_world(committing_sessions, make_settings)
    await world.execute("UPDATE review_runs SET status = 'completed'")
    await world.execute(
        "UPDATE repositories SET private = true, sandbox_approved = true "
        "WHERE id = :id",
        id=world.repository_id,
    )
    await world.execute("UPDATE app_settings SET sandbox_enabled = true")
    await _add_test(world, world.run_id)
    return world


async def _add_test(world: LlmWorld, run_id: int) -> None:
    await world.execute(
        "INSERT INTO generated_tests (review_run_id, path, name, line, status, "
        "attempts, code, code_sha256) VALUES "
        "(:run, 'a.py', 'f', 1, 'generated', 1, 'x', repeat('0', 64))",
        run=run_id,
    )


async def _may(world: LlmWorld, **changes: Any) -> bool:
    values: dict[str, Any] = {
        "run_id": world.run_id,
        "repository_id": world.repository_id,
        "current_version": "v1",
    }
    async with world.factory() as session:
        return await may_run_tests(session, TEST, **(values | changes))


Change = Callable[[LlmWorld], Awaitable[Any]]


def _sql(statement: str) -> Change:
    return lambda world: world.execute(statement)


async def _newer(world: LlmWorld) -> None:
    await world.add_run("a-newer-push")


async def _newer_and_skipped(world: LlmWorld) -> None:
    await _newer(world)
    await world.execute(
        "UPDATE review_runs SET status = 'superseded' WHERE id <> :id", id=world.run_id
    )


async def _off_and_on(world: LlmWorld) -> None:
    t = world.t
    await t.world.consent().disable_reviews(t.alice, t.repo_a)
    t.world.clock.advance(seconds=1)
    await t.world.consent().enable_reviews(t.alice, t.repo_a)


CHANGES: dict[str, Change] = {
    "consent": lambda world: world.withdraw_consent(),
    "off and on": _off_and_on,
    "newer": _newer,
    "newer, whatever became of it": _newer_and_skipped,
    "public": _sql("UPDATE repositories SET private = false"),
    "not approved": _sql("UPDATE repositories SET sandbox_approved = false"),
    "no test": _sql("DELETE FROM generated_tests"),
    "a test that was not written": _sql(
        "UPDATE generated_tests SET status = 'not_generated', reason = 'no_answer', "
        "code = NULL, code_sha256 = NULL"
    ),
    "switch": _sql("UPDATE app_settings SET sandbox_enabled = false"),
}


@pytest.mark.parametrize("name", CHANGES)
async def test_every_condition_alone(world: LlmWorld, name: str) -> None:
    assert await _may(world) is True
    await CHANGES[name](world)
    assert await _may(world) is False

    provider = answering()
    client = world.client(provider, stage=RunStage.SANDBOX)
    request = world.request(task=LlmTask.TESTS)
    assert await client.ask(request) is LlmRefusal.NOT_AUTHORIZED
    assert provider.requests == [] and await world.reservations() == []


async def test_without_the_row_of_switches_it_is_a_no(
    world: LlmWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(review_runs, "THE_ROW", 2)
    assert await _may(world) is False


async def test_another_run_repository_or_text(world: LlmWorld) -> None:
    assert not await _may(world, run_id=world.run_id + 1)
    assert not await _may(world, repository_id=world.repository_id + 1)
    assert not await _may(world, current_version="v2")


async def test_a_run_of_another_pull_request_is_in_nobodys_way(world: LlmWorld) -> None:
    await world.execute(
        "INSERT INTO review_runs (repository_id, installation_id, delivery_id, "
        "pull_request_number, status, event_received_at) SELECT repository_id, "
        "installation_id, 'other', 2, 'skipped_no_consent', now() FROM review_runs"
    )
    assert await _may(world) is True


@pytest.mark.parametrize("status", ["queued", "running", "superseded"])
async def test_only_after_the_review(world: LlmWorld, status: str) -> None:
    run_id = await world.add_run("another-one")
    if status != "running":
        await world.execute("DELETE FROM review_runs WHERE id = :id", id=run_id)
        await world.execute("DELETE FROM review_runs")
        run_id = await world.add_run("the-last-one")
        if status == "superseded":
            await world.execute("UPDATE review_runs SET status = 'superseded'")
    # Its test is not what is missing.
    await _add_test(world, run_id)
    assert await _may(world, run_id=run_id) is False


async def test_a_repair_is_sent_and_settled(world: LlmWorld) -> None:
    provider = answering()
    client = world.client(provider, stage=RunStage.SANDBOX)
    result = await client.ask(world.request(task=LlmTask.TESTS))
    assert isinstance(result, LlmAnswer) and not result.simulated
    assert len(provider.requests) == 1
    assert await world.statuses() == ["settled"]


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize(
    "task", [task for task in LlmTask if task is not LlmTask.TESTS]
)
async def test_any_other_task_is_refused_without_a_reservation(
    world: LlmWorld, task: LlmTask, live: bool
) -> None:
    provider = answering()
    client = world.client(
        provider, stage=RunStage.SANDBOX, settings={"openai_live": live}
    )
    assert await client.ask(world.request(task=task)) is LlmRefusal.NOT_AUTHORIZED
    assert provider.requests == []
    assert await world.reservations() == [] and await world.ledger() == []


@pytest.mark.parametrize("task", list(LlmTask))
async def test_the_usual_stage_still_refuses_a_completed_run(
    world: LlmWorld, task: LlmTask
) -> None:
    provider = answering()
    for client in (
        world.client(provider),
        world.client(provider, stage=RunStage.REVIEW),
    ):
        assert await client.ask(world.request(task=task)) is LlmRefusal.NOT_AUTHORIZED
    assert provider.requests == [] and await world.reservations() == []


@pytest.mark.parametrize("name", CHANGES)
async def test_the_same_question_again_after_the_reservation(
    world: LlmWorld, name: str
) -> None:
    gate = world.gate()
    real = gate.reserve

    async def reserve(**values: Any) -> Any:
        reserved = await real(**values)
        await CHANGES[name](world)
        return reserved

    gate.reserve = reserve  # type: ignore[method-assign]
    provider = answering()
    client = world.client(provider, gate=gate, stage=RunStage.SANDBOX)
    result = await client.ask(world.request(task=LlmTask.TESTS))
    assert result is LlmRefusal.NOT_AUTHORIZED
    assert provider.requests == []
    assert await world.statuses() == ["released"]


async def test_the_emergency_stop_counts_here_too(world: LlmWorld) -> None:
    await world.execute("UPDATE app_settings SET ai_emergency_stop = true")
    provider = answering()
    client = world.client(provider, stage=RunStage.SANDBOX)
    result = await client.ask(world.request(task=LlmTask.TESTS))
    assert result is LlmRefusal.BUDGET
    assert provider.requests == []


@pytest.mark.parametrize("ctx", [None, UserContext(1)])
async def test_only_the_system_may_ask(ctx: Any) -> None:
    nobody: Any = None
    with pytest.raises(TypeError, match="SystemContext"):
        await may_run_tests(
            nobody, ctx, run_id=1, repository_id=1, current_version="v1"
        )


def test_both_questions_are_one_piece_of_code() -> None:
    import inspect

    for question in (may_process_run, may_run_tests):
        source = inspect.getsource(question)
        assert source.count("_still_authorized(") == 1
        assert "reviews_allowed" not in source and "consent_id" not in source
    shared = inspect.getsource(review_runs._still_authorized)
    assert "reviews_allowed(current_version, event=event)" in shared
    assert "Repository.installation_id == ReviewRun.installation_id" in shared
