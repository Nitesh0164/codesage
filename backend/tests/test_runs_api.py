"""``/api/v1/repos/{repo_id}/runs`` through the real application and PostgreSQL.

installation 4242: repositories 701, 702     installation 5151: 703
ALICE: 701 admin, 702 read                   BOB: 703 write
"""

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.api.routes.runs import Usage
from app.core.config import Settings
from app.main import create_app
from app.models import NoTestReason, ToolName, ToolOutcome
from app.models.sandbox_execution import SandboxOutcome, SandboxReason
from app.repositories import findings as store
from app.repositories.findings import NewFinding, NewToolCall
from app.repositories.generated_tests import NewTest, add_tests, purge_test_code
from app.repositories.run_processing import start_run
from app.repositories.sandbox_executions import (
    Attempt,
    finish_attempts,
    purge_sandbox_texts,
    take_tests,
)
from app.review.findings import Category, Finding, Severity, Source
from app.services.sessions import SignedInUser
from support.access import MAX_AGE
from support.accounts import SessionFactory
from support.authz import NO_SUCH_ID, Api, build_api, without_request_id
from support.budget import insert_periods, insert_price, insert_reservation, set_state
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
from support.runs import TEST, RunScene, run_scene, sha

SettingsFactory = Callable[..., Settings]

NOT_FOUND = {"error": {"code": "not_found", "message": "Resource not found."}}
LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)
NOW = datetime(2026, 12, 1, 12, 30, tzinfo=UTC)
PARTS = ("", "/findings", "/tool-calls", "/usage", "/tests")

FOUND = NewFinding(
    Finding(
        path="src/app.py",
        line=3,
        end_line=4,
        severity=Severity.HIGH,
        category=Category.BUG,
        source=Source.MODEL,
        confidence=0.75,
        title="A title",
        message="A message",
        suggestion="x = 1",
    ),
    "a" * 64,
    snippet="x = 2",
)
LOOKED = NewToolCall(
    1, ToolName.READ_FILE, ToolOutcome.OK, 12, "src/app.py", (1, 60), "b" * 64
)

WRITTEN = NewTest("src/app.py", "Shop.buy", 3, 1, code="def test_buy(): ...")
NOT_WRITTEN = NewTest("src/app.py", "sell", 9, 0, reason=NoTestReason.NO_ROOM)


@pytest.fixture
async def s(session_factory: SessionFactory) -> RunScene:
    return await run_scene(session_factory)


@pytest.fixture
def api(make_settings: SettingsFactory, s: RunScene) -> Api:
    return build_api(create_app(make_settings()), s.t.world)


def url(s: RunScene, run_id: int | None = None, part: str = "", repo: int = 0) -> str:
    runs = f"/api/v1/repos/{repo or s.t.repo_a}/runs"
    return runs if run_id is None else f"{runs}/{run_id}{part}"


async def get(
    api: Api, user: SignedInUser | None, address: str, **params: Any
) -> httpx.Response:
    async with api.browser(user) as browser:
        return await browser.get(address, params=params)


async def told(api: Api, user: SignedInUser, address: str, **params: Any) -> Any:
    answer = await get(api, user, address, **params)
    assert answer.status_code == 200, answer.text
    assert answer.headers["cache-control"] == "no-store"
    return answer.json()


async def reviewed(s: RunScene, *, number: int = 7) -> int:
    """A run that is under way, with a finding and a tool call."""
    run_id = await s.run(number=number)
    async with s.t.world.factory() as session, session.begin():
        assert await start_run(session, TEST, run_id, accepted_since=LONG_AGO, now=NOW)
        await store.add_findings(session, TEST, run_id, [FOUND])
        await store.add_tool_call(session, TEST, run_id, LOOKED)
        await add_tests(session, TEST, run_id, [WRITTEN, NOT_WRITTEN])
    return run_id


async def transfer(s: RunScene, installation_id: int, minute: int) -> None:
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


# --- What is told ----------------------------------------------------------------


async def test_a_run_says_how_it_went(api: Api, s: RunScene) -> None:
    run_id = await reviewed(s)
    await s.sql(
        "UPDATE review_runs SET status = 'completed', head_sha = :head, "
        "base_sha = :base, finished_at = :end, files_reviewed = 2, files_left_out = 1",
        head=sha("head"),
        base=sha("base"),
        end=NOW,
    )
    row = await s.row(run_id)

    run = await told(api, s.t.alice, url(s, run_id))

    assert datetime.fromisoformat(run.pop("created_at")) == row.created_at
    assert run == {
        "id": run_id,
        "pull_request_number": 7,
        "status": "completed",
        "end_reason": None,
        "started_at": "2026-12-01T12:30:00Z",
        "finished_at": "2026-12-01T12:30:00Z",
        "head_sha": sha("head"),
        "base_sha": sha("base"),
        "files_reviewed": 2,
        "files_left_out": 1,
    }
    # The list says the same about it.
    listed = await told(api, s.t.alice, url(s))
    assert listed["next_before"] is None
    assert listed["runs"] == [await told(api, s.t.alice, url(s, run_id))]


async def test_the_list_comes_in_pages_newest_first(api: Api, s: RunScene) -> None:
    ids = [await s.run(number=number) for number in range(1, 6)][::-1]
    shown: list[int] = []
    before: dict[str, int] = {}
    for size in (2, 2, 1):
        page = await told(api, s.t.alice, url(s), limit=2, **before)
        assert len(page["runs"]) == size
        shown += [run["id"] for run in page["runs"]]
        before = {"before": page["next_before"]}
    assert shown == ids
    assert before == {"before": None}


@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"limit": 101}, {"before": 0}, {"before": 2**63}, {"limit": "x"}],
    ids=str,
)
async def test_a_page_has_limits(api: Api, s: RunScene, params: dict[str, Any]) -> None:
    assert (await get(api, s.t.alice, url(s), **params)).status_code == 422


async def test_findings_and_where_the_model_looked(api: Api, s: RunScene) -> None:
    run_id = await reviewed(s)

    [finding] = (await told(api, s.t.alice, url(s, run_id, "/findings")))["findings"]
    assert finding.pop("id") > 0
    # The fingerprint is ours and not in it.
    assert finding == {
        "path": "src/app.py",
        "line": 3,
        "end_line": 4,
        "severity": "high",
        "category": "bug",
        "source": "model",
        "confidence": 0.75,
        "rule": None,
        "title": "A title",
        "message": "A message",
        "suggestion": "x = 1",
        "snippet": "x = 2",
        "code_purged_at": None,
    }
    [call] = (await told(api, s.t.alice, url(s, run_id, "/tool-calls")))["tool_calls"]
    assert call.pop("id") > 0 and call.pop("created_at")
    assert call == {
        "step": 1,
        "tool": "read_file",
        "outcome": "ok",
        "path": "src/app.py",
        "line_start": 1,
        "line_end": 60,
        "duration_ms": 12,
    }


async def test_a_finding_without_its_code_says_since_when(
    api: Api, s: RunScene
) -> None:
    run_id = await reviewed(s)
    async with s.t.world.factory() as session, session.begin():
        later = datetime(2100, 1, 1, tzinfo=UTC)
        assert await store.purge_code(session, TEST, before=later) == 1

    [finding] = (await told(api, s.t.alice, url(s, run_id, "/findings")))["findings"]
    assert finding["code_purged_at"] is not None
    for name in ("title", "message", "suggestion", "snippet"):
        assert finding[name] is None
    assert (finding["path"], finding["line"]) == ("src/app.py", 3)


async def test_a_run_without_anything(api: Api, s: RunScene) -> None:
    run_id = await s.run()
    assert await told(api, s.t.alice, url(s, run_id, "/findings")) == {"findings": []}
    assert await told(api, s.t.alice, url(s, run_id, "/tests")) == {
        "tests": [],
        "writing_enabled": False,
    }
    calls = await told(api, s.t.alice, url(s, run_id, "/tool-calls"))
    assert calls == {"tool_calls": []}
    assert await told(api, s.t.alice, url(s, run_id, "/usage")) == {
        "calls": [],
        "total_usd": "0",
        "total_is_final": True,
    }


# --- The tests the model wrote ------------------------------------------------------


async def _tests(api: Api, s: RunScene, run_id: int) -> list[Any]:
    answer = await told(api, s.t.alice, url(s, run_id, "/tests"))
    return list(answer["tests"])


async def _run_twice(s: RunScene, run_id: int) -> None:
    """It failed, was repaired, and failed again."""
    async with s.t.world.factory() as session, session.begin():
        [taken] = await take_tests(session, TEST, run_id)
        ends = [
            Attempt(
                taken.id,
                1,
                SandboxOutcome.REPAIRED,
                SandboxReason.TEST_BROKEN,
                duration_ms=1_200,
                install_ms=3_000,
                output="E   NameError",
            ),
            Attempt(
                taken.id,
                2,
                SandboxOutcome.REGRESSION_CANDIDATE,
                SandboxReason.EXPECTATION_NOT_MET,
                duration_ms=900,
                output="E   assert 1 == 2",
                code="def test_buy(): assert buy() == 2",
            ),
        ]
        assert await finish_attempts(session, TEST, run_id, ends)


async def test_tests_and_why_there_is_none(api: Api, s: RunScene) -> None:
    run_id = await reviewed(s)

    first, second = await _tests(api, s, run_id)

    assert first.pop("id") < second.pop("id")
    # The hash is ours and not in it.
    assert first == {
        "path": "src/app.py",
        "name": "Shop.buy",
        "line": 3,
        "status": "generated",
        "reason": None,
        "code": "def test_buy(): ...",
        "code_purged_at": None,
        "attempts": [],
    }
    assert second == {
        "path": "src/app.py",
        "name": "sell",
        "line": 9,
        "status": "not_generated",
        "reason": "no_room",
        "code": None,
        "code_purged_at": None,
        "attempts": [],
    }


async def test_every_attempt_with_what_pytest_said(api: Api, s: RunScene) -> None:
    run_id = await reviewed(s)
    # Another run has its own.
    other = await reviewed(s, number=8)
    await _run_twice(s, run_id)

    written, none = await _tests(api, s, run_id)

    assert none["attempts"] == []
    first, second = written["attempts"]
    for one in (first, second):
        assert one.pop("created_at") and one.pop("finished_at")
    assert first == {
        "attempt": 1,
        "outcome": "repaired",
        "reason": "test_broken",
        "limit_hit": None,
        "duration_ms": 1_200,
        "install_ms": 3_000,
        "output": "E   NameError",
        "code": None,
        "purged_at": None,
    }
    assert second == {
        "attempt": 2,
        "outcome": "regression_candidate",
        "reason": "expectation_not_met",
        "limit_hit": None,
        "duration_ms": 900,
        "install_ms": None,
        "output": "E   assert 1 == 2",
        "code": "def test_buy(): assert buy() == 2",
        "purged_at": None,
    }
    assert [one["attempts"] for one in await _tests(api, s, other)] == [[], []]


async def test_deleted_code_of_tests_says_since_when(api: Api, s: RunScene) -> None:
    run_id = await reviewed(s)
    await _run_twice(s, run_id)
    later = datetime(2100, 1, 1, tzinfo=UTC)
    async with s.t.world.factory() as session, session.begin():
        assert await purge_test_code(session, TEST, before=later) == 1
        assert await purge_sandbox_texts(session, TEST, before=later) == 2

    written, _ = await _tests(api, s, run_id)

    assert (written["code"], written["status"]) == (None, "generated")
    assert written["code_purged_at"] is not None
    for one in written["attempts"]:
        assert (one["output"], one["code"]) == (None, None)
        assert one["purged_at"] is not None


async def test_whether_tests_are_written_now(
    make_settings: SettingsFactory, s: RunScene
) -> None:
    run_id = await s.run()
    api = build_api(create_app(make_settings(review_generate_tests=True)), s.t.world)
    answer = await told(api, s.t.alice, url(s, run_id, "/tests"))
    assert answer == {"tests": [], "writing_enabled": True}


async def test_me_tells_the_name_of_the_app(
    make_settings: SettingsFactory, s: RunScene
) -> None:
    for slug in (None, "a-name"):
        app = create_app(make_settings(github_app_slug=slug))
        me = await told(build_api(app, s.t.world), s.t.alice, "/api/v1/me")
        assert me["github_app_slug"] == slug


# --- What it did cost --------------------------------------------------------------


async def spend(s: RunScene, run_id: int, *states: str, entry: bool = True) -> None:
    """One reservation per state, in this order."""
    async with s.t.world.factory() as session, session.begin():
        found = await session.execute(text("SELECT id FROM model_prices"))
        price = found.scalar() or await insert_price(session)
        found = await session.execute(text("SELECT count(*) FROM budget_periods"))
        assert found.scalar_one() == 0, "once per test"
        periods = await insert_periods(session)
        for state in states:
            reservation = await insert_reservation(session, price, periods, run=run_id)
            if state == "reserved":
                continue
            if state != "released":
                await set_state(session, reservation, "dispatched")
            if state != "dispatched":
                await set_state(session, reservation, state)
            if entry and state not in ("released", "dispatched"):
                await _entry(session, run_id, reservation)


async def _entry(session: Any, run_id: int, reservation: int | None) -> None:
    await session.execute(
        text(
            "INSERT INTO usage_ledger (reservation_id, repository_id, review_run_id, "
            "provider, model, task, reasoning_effort, outcome, duration_ms) VALUES "
            "(:reservation, 1, :run, :provider, 'a-model', 'review', 'low', "
            "'answered', 40)"
        ),
        {
            "reservation": reservation,
            "run": run_id,
            "provider": "fake" if reservation is None else "openai",
        },
    )


async def test_every_call_with_tokens_and_exact_money(api: Api, s: RunScene) -> None:
    run_id = await reviewed(s)
    await spend(s, run_id, "settled", "settled_unknown", "not_charged", "released")

    usage = await told(api, s.t.alice, url(s, run_id, "/usage"))

    first, second, third = usage["calls"]
    assert first.pop("at")
    assert first == {
        "simulated": False,
        "outcome": "answered",
        "task": "review",
        "model": "a-model",
        "reasoning_effort": "low",
        "duration_ms": 40,
        "input_tokens": 100,
        "cached_input_tokens": 0,
        "output_tokens": 100,
        "cost_usd": "0.00100000",
        "cost_is_exact": True,
    }
    # Nobody knows what the second one used. It counts with the most it can be.
    assert (second["input_tokens"], second["cost_is_exact"]) == (None, False)
    assert (third["cost_usd"], third["cost_is_exact"]) == ("0.00000000", True)
    async with s.t.world.factory() as session:
        total = await session.scalar(
            text("SELECT sum(charged_usd)::text FROM budget_reservations")
        )
    assert usage["total_usd"] == total
    assert usage["total_is_final"] is True


async def test_a_call_under_way_or_without_its_entry_is_not_hidden(
    api: Api, s: RunScene
) -> None:
    run_id = await reviewed(s)
    await spend(s, run_id, "settled", "reserved", "dispatched", entry=False)

    usage = await told(api, s.t.alice, url(s, run_id, "/usage"))

    # Only set aside is no call yet.
    lost, open_ = usage["calls"]
    assert (lost["outcome"], lost["cost_usd"]) == (None, "0.00100000")
    assert (open_["outcome"], open_["cost_usd"]) == (None, None)
    assert open_["cost_is_exact"] is False
    assert (usage["total_usd"], usage["total_is_final"]) == ("0.00100000", False)


async def test_a_simulated_call_says_so_and_costs_nothing(
    api: Api, s: RunScene
) -> None:
    run_id, other = await reviewed(s), await reviewed(s, number=8)
    async with s.t.world.factory() as session, session.begin():
        await _entry(session, run_id, None)

    usage = await told(api, s.t.alice, url(s, run_id, "/usage"))
    [call] = usage["calls"]
    assert (call["simulated"], call["cost_usd"], call["input_tokens"]) == (
        True,
        "0",
        None,
    )
    # The calls of one run are not those of another.
    assert (await told(api, s.t.alice, url(s, other, "/usage")))["calls"] == []


# --- Who is told -------------------------------------------------------------------


async def _is_nothing(api: Api, user: SignedInUser, address: str) -> None:
    answer = await get(api, user, address)
    assert (answer.status_code, without_request_id(answer.json())) == (404, NOT_FOUND)


@pytest.mark.parametrize("part", PARTS)
async def test_a_run_of_another_repository_is_no_run(
    api: Api, s: RunScene, part: str
) -> None:
    run_id = await reviewed(s)
    t = s.t
    # Not Bob's repository; his own one; another one of Alice; no such run or
    # repository.
    await _is_nothing(api, t.bob, url(s, run_id, part))
    await _is_nothing(api, t.bob, url(s, run_id, part, t.repo_c))
    await _is_nothing(api, t.alice, url(s, run_id, part, t.repo_b))
    await _is_nothing(api, t.alice, url(s, NO_SUCH_ID, part))
    await _is_nothing(api, t.alice, url(s, run_id, part, NO_SUCH_ID))
    assert (await get(api, None, url(s, run_id, part))).status_code == 401
    assert (await get(api, t.alice, url(s, run_id, part))).status_code == 200


async def test_the_list_is_about_one_repository(api: Api, s: RunScene) -> None:
    await reviewed(s)
    await _is_nothing(api, s.t.bob, url(s))
    for user, repo in ((s.t.bob, s.t.repo_c), (s.t.alice, s.t.repo_b)):
        assert (await told(api, user, url(s, repo=repo)))["runs"] == []
    assert (await get(api, None, url(s))).status_code == 401


async def test_reading_the_repository_is_enough(api: Api, s: RunScene) -> None:
    run_id = await reviewed(s)
    await s.t.world.sync(s.t.alice, i4242={REPO_A: "read", REPO_B: "read"})
    for part in PARTS:
        await told(api, s.t.alice, url(s, run_id, part))


@pytest.mark.parametrize("part", PARTS)
async def test_after_a_transfer_nothing_of_before_is_told(
    api: Api, s: RunScene, part: str
) -> None:
    run_id = await reviewed(s)
    await transfer(s, OTHER_INSTALLATION_ID, 5)
    await s.t.world.sync(s.t.alice, i4242={REPO_B: "read"})
    await s.t.world.sync(s.t.bob, i5151={REPO_A: "admin", REPO_C: "write"})

    assert (await told(api, s.t.bob, url(s)))["runs"] == []
    for user in (s.t.bob, s.t.alice):
        await _is_nothing(api, user, url(s, run_id, part))

    # It is still there when the repository comes back.
    await transfer(s, INSTALLATION_ID, 6)
    await s.t.world.sync(s.t.alice, i4242={REPO_A: "read", REPO_B: "read"})
    await told(api, s.t.alice, url(s, run_id, part))


async def test_access_that_is_too_old_is_none(api: Api, s: RunScene) -> None:
    run_id = await reviewed(s)
    s.t.world.clock.advance(seconds=MAX_AGE.total_seconds() + 1)
    await _is_nothing(api, s.t.alice, url(s))
    for part in PARTS:
        await _is_nothing(api, s.t.alice, url(s, run_id, part))


@pytest.mark.parametrize("run_id", ["0", "-1", "x", str(2**63)])
async def test_what_is_no_id_is_refused(api: Api, s: RunScene, run_id: str) -> None:
    answer = await get(api, s.t.alice, f"{url(s)}/{run_id}")
    assert answer.status_code == 422


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_nothing_can_be_changed_here(api: Api, s: RunScene, method: str) -> None:
    run_id = await reviewed(s)
    async with api.browser(s.t.alice) as browser:
        headers = api.csrf(s.t.alice)
        for part in PARTS:
            answer = await browser.request(
                method, url(s, run_id, part), headers=headers
            )
            assert answer.status_code == 405


def test_small_amounts_are_written_in_full() -> None:
    """Not as 1E-8, which is what Python writes."""
    usage = Usage(calls=[], total_usd=Decimal("0.00000001"), total_is_final=True)
    assert usage.model_dump(mode="json")["total_usd"] == "0.00000001"
