"""A review from the queued run to the stored findings."""

import json
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import select, text
from structlog.testing import capture_logs

from app.github.errors import GitHubUnavailableError
from app.llm.types import (
    EarlierAnswer,
    LlmAnswer,
    LlmFailure,
    LlmRefusal,
    LlmRequest,
    LlmResult,
    ToolCall,
)
from app.models import LlmOutcome, RunEnd
from app.models.base import Base
from app.review.diff import FileStatus
from app.review.findings import Source
from app.review.static_analysis import AnalysisResult, Failure
from app.services.pull_reader import PullReader
from app.services.reviewer import AiReviewer
from app.services.run_processing import COMPLETED, TAKEN_OVER
from support.accounts import SessionFactory
from support.budget import insert_price
from support.llm import LlmWorld, ScriptedProvider, SettingsFactory, answering
from support.runs import LIMITS, Hook, RunScene, added, run_scene

pytestmark = pytest.mark.db

LEAK = "leak-marker-77ab"
# DUMMY, TEST-ONLY VALUE - not a secret.
# pragma: allowlist nextline secret
SECRET = "ghp" + "_" + "a1B2" * 9
# Line 2: ruff finds an undefined name.
CODE = f"def one():\n    return undefined_name  # {LEAK}\n\n\nTOKEN = '{SECRET}'\n"


def _item(**changes: Any) -> dict[str, Any]:
    return {
        "path": "app/one.py",
        "line": 1,
        "end_line": 2,
        "severity": "high",
        "category": "bug",
        "confidence": 0.9,
        "title": f"Wrong {LEAK}",
        "message": "It fails.",
        "suggestion": None,
        **changes,
    }


def _answer(*items: dict[str, Any], **changes: Any) -> LlmAnswer:
    values: dict[str, Any] = {
        "text": json.dumps({"findings": list(items)}),
        "truncated": False,
        "simulated": False,
    }
    return LlmAnswer(**(values | changes))


def _reads(path: str, name: str = "read_file") -> LlmAnswer:
    call = ToolCall(
        "c1", name, json.dumps({"path": path, "start_line": 1, "end_line": 3})
    )
    return LlmAnswer("", False, False, (call,), EarlierAnswer("[]", ("c1",), 20))


class Client:
    def __init__(self, *script: LlmResult) -> None:
        self.script = list(script)
        self.asked: list[LlmRequest] = []
        self.during: Hook | None = None

    async def ask(self, request: LlmRequest) -> LlmResult:
        self.asked.append(request)
        if self.during is not None:
            await self.during()
        return self.script.pop(0)


class Scene:
    def __init__(self, runs: RunScene, make_settings: SettingsFactory) -> None:
        self.runs = runs
        self.make_settings = make_settings

    async def review(self, client: Any, max_bytes: int = 5_000) -> tuple[int, str]:
        github: Any = self.runs.github
        reader = PullReader(github, replace(LIMITS, max_bytes=max_bytes))
        reviewer = AiReviewer(self.runs.t.world.factory, client, self.make_settings())
        run_id = await self.runs.run()
        processor = self.runs.processor(reviewer=reviewer, reader=reader)
        return run_id, await processor.process(run_id)

    async def table(self, name: str) -> list[Any]:
        async with self.runs.t.world.factory() as session:
            found = await session.execute(
                select(Base.metadata.tables[name]).order_by(text("id"))
            )
            return list(found.all())


@pytest.fixture
async def s(session_factory: SessionFactory, make_settings: SettingsFactory) -> Scene:
    runs = await run_scene(session_factory)
    runs.github.add("app/one.py", CODE)
    return Scene(runs, make_settings)


async def test_what_the_model_and_the_tools_found_is_stored(s: Scene) -> None:
    run_id, outcome = await s.review(Client(_answer(_item())))

    assert outcome == COMPLETED
    rows = await s.table("findings")
    assert {row.source for row in rows} >= {"model"}
    first = next(row for row in rows if row.source == "model")
    assert (first.review_run_id, first.path, first.line) == (run_id, "app/one.py", 1)
    assert first.snippet == f"def one():\n    return undefined_name  # {LEAK}"
    assert len(first.fingerprint) == 64
    assert SECRET not in str(rows)
    run = await s.runs.row(run_id)
    assert (run.files_reviewed, run.files_left_out) == (1, 0)


async def test_no_secret_is_sent(s: Scene) -> None:
    client = Client(_reads("app/one.py"), _answer())
    await s.review(client)
    sent = [request.content for request in client.asked]
    sent += [r.output for q in client.asked for t in q.turns for r in t.results]
    assert len(sent) == 3
    assert SECRET not in "".join(sent)


async def test_the_trace_says_where_and_not_what(s: Scene) -> None:
    s.runs.github.texts["app/two.py"] = f"a = '{SECRET}'\nb = 2\n"
    client = Client(
        _reads("app/two.py"), _reads(f"{LEAK}/.env"), _reads("x", "merge"), _answer()
    )
    run_id, outcome = await s.review(client)

    assert outcome == COMPLETED
    read, env, merge = await s.table("tool_calls")
    assert (read.review_run_id, read.step, read.tool) == (run_id, 1, "read_file")
    assert (read.path, read.line_start, read.line_end) == ("app/two.py", 1, 2)
    assert (read.outcome, len(read.result_sha256)) == ("ok", 64)
    assert (env.step, env.outcome, env.path) == (2, "refused", None)
    assert (merge.tool, merge.outcome) == ("unknown", "refused")
    assert LEAK not in str([read, env, merge])


async def test_the_log_holds_no_code(s: Scene) -> None:
    with capture_logs() as logs:
        await s.review(Client(_reads("app/one.py"), _answer(_item())))
    assert {"review_by_model", "findings_stored"} <= {line["event"] for line in logs}
    assert LEAK not in str(logs)
    assert SECRET not in str(logs)
    assert "app/one.py" not in str(logs)


@pytest.mark.parametrize(
    ("answer", "end"),
    [
        (_answer(simulated=True), RunEnd.AI_OFF),
        (LlmRefusal.NOT_AUTHORIZED, RunEnd.NOT_AUTHORIZED),
        (LlmRefusal.BUDGET, RunEnd.AI_UNAVAILABLE),
        (LlmRefusal.NO_PROVIDER, RunEnd.AI_UNAVAILABLE),
        (LlmFailure(LlmOutcome.TIMEOUT), RunEnd.AI_FAILED),
        (_answer(text="Looks good!"), RunEnd.AI_FAILED),
    ],
)
async def test_without_a_review_nothing_is_stored(
    s: Scene, answer: LlmResult, end: RunEnd
) -> None:
    run_id, outcome = await s.review(Client(answer))
    assert outcome == end
    assert await s.runs.ended(run_id) == (end.status.value, end.value)
    # Not even what ruff has found: it would look like a review.
    assert await s.table("findings") == []


async def test_a_budget_that_ends_in_the_middle_leaves_a_part(s: Scene) -> None:
    for name in ("two", "three"):
        s.runs.github.add(f"app/{name}.py", ("# " + "word " * 80 + "\n") * 12)
    client = Client(_answer(_item()), LlmRefusal.BUDGET)
    run_id, outcome = await s.review(client, max_bytes=50_000)
    assert outcome == COMPLETED
    run = await s.runs.row(run_id)
    assert run.files_left_out > 0
    assert run.files_reviewed + run.files_left_out == 3


async def test_consent_that_ends_while_a_tool_reads_ends_the_review(s: Scene) -> None:
    client = Client(_reads("app/two.py"), _answer(_item()))
    client.during = s.runs.withdraw
    run_id, outcome = await s.review(client)
    assert outcome == RunEnd.NOT_AUTHORIZED
    assert len(client.asked) == 1
    assert "app/two.py" not in s.runs.github.calls
    assert await s.table("findings") == []


async def test_github_that_fails_while_a_tool_reads_ends_the_review(s: Scene) -> None:
    async def down() -> None:
        raise GitHubUnavailableError("timeout")

    s.runs.github.during["app/two.py"] = down
    client = Client(_reads("app/two.py"), _answer(_item()))
    _, outcome = await s.review(client)
    assert outcome == RunEnd.GITHUB_UNAVAILABLE
    assert [row.outcome for row in await s.table("tool_calls")] == ["failed"]


@pytest.mark.parametrize("script", [[_answer(_item())], [_reads("app/one.py")]])
async def test_a_newer_push_in_the_meantime_keeps_everything_out(
    s: Scene, script: list[LlmResult]
) -> None:
    client = Client(*script, _answer(_item()))

    async def push() -> None:
        client.during = None
        await s.runs.accept()

    client.during = push
    _, outcome = await s.review(client)
    assert outcome == TAKEN_OVER
    assert len(client.asked) == 1
    assert await s.table("findings") == []
    assert await s.table("tool_calls") == []


async def test_a_line_too_long_to_be_shown_counts_as_left_out(s: Scene) -> None:
    """Otherwise a long line would be the place to hide something."""
    s.runs.github.add("app/two.py", "x = 1" + " " * 4_000 + "; evil()\n")
    client = Client(_answer())
    run_id, outcome = await s.review(client, max_bytes=50_000)
    assert outcome == COMPLETED
    assert "[REDACTED:long_line]" in client.asked[0].content
    assert "evil()" not in client.asked[0].content
    run = await s.runs.row(run_id)
    assert (run.files_reviewed, run.files_left_out) == (2, 1)


async def test_a_change_without_room_is_named_and_counts_as_left_out(
    s: Scene,
) -> None:
    """Small harmless hunks, and a large one with the bad part."""
    lines = ["x = 1", *["# " + "word " * 80] * 20]
    patch = "@@ -0,0 +1,1 @@\n+x = 1\n@@ -49,0 +51,20 @@\n" + "\n".join(
        "+" + line for line in lines[1:]
    )
    content = "\n".join([lines[0], *["pass"] * 49, *lines[1:]]) + "\n"
    s.runs.github.entries = [
        added(
            "app/big.py", content, status=FileStatus.MODIFIED, patch=patch, additions=21
        )
    ]
    s.runs.github.texts["app/big.py"] = content
    client = Client(_answer(), _answer())
    run_id, outcome = await s.review(client, max_bytes=50_000)
    assert outcome == COMPLETED
    assert "had no room: lines 51-70" in client.asked[0].content
    run = await s.runs.row(run_id)
    assert (run.files_reviewed, run.files_left_out) == (1, 1)
    # So the same commits are not taken for reviewed.
    _, outcome = await s.review(client, max_bytes=50_000)
    assert outcome == COMPLETED


async def test_through_the_real_client_with_the_ai_switched_off(s: Scene) -> None:
    """As it is delivered: no provider, no price, nothing reserved."""
    world = LlmWorld(s.runs.t, s.runs.t.world.factory, s.make_settings, run_id=0)
    client = world.client(None, settings={"openai_live": False})
    _, outcome = await s.review(client)
    assert outcome == RunEnd.AI_OFF
    assert await s.table("budget_reservations") == []
    assert await s.table("findings") == []


async def test_through_the_real_client_with_a_price_and_a_budget(
    s: Scene,
) -> None:
    async with s.runs.t.world.factory() as session, session.begin():
        await insert_price(session)
        await session.execute(text("UPDATE app_settings SET ai_enabled = true"))
    world = LlmWorld(s.runs.t, s.runs.t.world.factory, s.make_settings, run_id=0)
    provider: ScriptedProvider = answering(text=json.dumps({"findings": [_item()]}))
    run_id, outcome = await s.review(world.client(provider))

    assert outcome == COMPLETED
    (request,) = provider.requests
    assert SECRET not in request.content
    (entry,) = await s.table("usage_ledger")
    assert entry.outcome == "answered"
    assert [row.review_run_id for row in await s.table("findings")][:1] == [run_id]


# --- Green only if everything was looked at -------------------------------------------


async def _complete(s: Scene, *script: LlmResult) -> bool:
    _, outcome = await s.review(Client(*script), max_bytes=50_000)
    assert outcome == COMPLETED
    (reviewed,) = s.runs.publisher.published
    return reviewed.complete


async def test_a_review_of_everything_is_complete(s: Scene) -> None:
    s.runs.github.entries.append(added("README.md", "hello\n"))
    assert await _complete(s, _answer())


@pytest.mark.parametrize(
    ("path", "content"),
    [
        ("app/made.py", "# @generated\nx = 1\n"),
        ("vendor/lib.py", "x = 1\n"),
        ("app/big.py", ("# " + "word " * 80 + "\n") * 20),
        ("app/long.py", "x = 1  # " + "word " * 1_000 + "\n"),
        ("app/broken.py", "def (:\n"),
    ],
)
async def test_a_file_that_hides_from_the_review_makes_it_incomplete(
    s: Scene, path: str, content: str
) -> None:
    s.runs.github.add(path, content)
    assert not await _complete(s, _answer())


async def test_a_finding_that_got_lost_makes_it_incomplete(s: Scene) -> None:
    assert not await _complete(s, _answer(_item(line=4_000, end_line=4_000)))


async def test_a_tool_that_failed_makes_it_incomplete(
    s: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failed(*_: Any, **__: Any) -> AnalysisResult:
        return AnalysisResult((), {Source.BANDIT: next(iter(Failure))}, frozenset())

    monkeypatch.setattr("app.services.reviewer.analyse", failed)
    assert not await _complete(s, _answer())
