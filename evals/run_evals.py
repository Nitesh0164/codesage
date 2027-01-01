"""Runs the review on the cases in ``cases/`` and measures what it finds.

    static      ruff and bandit alone. No model, no cost: really measured.
    stand-in    the whole review, but the answers come from a file. Tests this program
                and says NOTHING about the quality. Always marked ``simulated``.
    real        the whole review with the model. See ``live.py``. Costs money.
    table       the rows for the README, from results that were really measured.

The review is the one of the application (``app.review``, ``app.testgen``), called
directly: no GitHub, no queue. Each run is written to ``results/`` and never changed
afterwards. How to call it is in README.md.
"""

import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import re
import secrets
import subprocess
import sys
import time
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.llm.tokens import max_input_tokens
from app.llm.types import (
    EarlierAnswer,
    LlmAnswer,
    LlmRequest,
    LlmResult,
    ToolCall,
)
from app.models import LlmTask
from app.review.agent import AgentFile, Ask, Limits, ReviewAgent
from app.review.findings import Finding
from app.review.merge import merge
from app.review.static_analysis import AnalysisResult, analyse
from app.review.tools import Toolbox, ToolOutcome
from app.services.reviewer import ANALYSIS_SECONDS
from app.testgen.generate import GeneratedTest, NotGenerated, TestWriter
from app.testgen.targets import StyleHints, find_targets
from cases import (
    ARMS,
    HERE,
    STATIC,
    Arm,
    Case,
    EvalError,
    Line,
    OpenLine,
    load_cases,
)
from metrics import Reported, Share, mean, percentile, score

RESULTS = HERE / "results"
BACKEND_APP = HERE.parent / "backend" / "src" / "app"

NOT_MEASURED = "not measured (needs the sandbox)"


# --- Who answers ----------------------------------------------------------------------


class StandIn:
    """Answers from a file: for each case what the "model" says, step by step.

    Its answers do not say that they are simulated. Otherwise the review would stop at
    once (rightly so), and nothing behind it would be tested. So the RESULT is marked:
    ``run`` knows nothing but ``simulated=True`` for it.
    """

    def __init__(self, script: Mapping[str, Mapping[str, Sequence[Any]]]) -> None:
        self._script = script

    @asynccontextmanager
    async def open(self, arm: Arm, case: Case) -> AsyncIterator[Line]:
        said = self._script.get(case.id, {})
        review = iter(said.get("review", ()))
        tests = iter(said.get("tests", ()))

        async def ask(request: LlmRequest) -> LlmResult:
            if request.task is LlmTask.TESTS:
                return _said(next(tests, {"code": None}))
            return _said(next(review, {"findings": []}))

        yield Line(ask)


def _said(step: Mapping[str, Any]) -> LlmAnswer:
    if "tool" not in step:
        return LlmAnswer(json.dumps(step), truncated=False, simulated=False)
    call = ToolCall("call_1", step["tool"], json.dumps(step["arguments"]))
    earlier = EarlierAnswer("[]", (call.call_id,), 1)
    return LlmAnswer("", False, False, (call,), earlier)


class _Counted:
    """Passes on, and counts what the limits of a run are about."""

    def __init__(self, ask: Ask) -> None:
        self._ask = ask
        self.calls = 0
        self.input_tokens = 0
        self.simulated = False

    async def __call__(self, request: LlmRequest) -> LlmResult:
        self.calls += 1
        self.input_tokens += max_input_tokens(
            request.instructions,
            request.content,
            tools=request.tools,
            output=request.output,
            turns=request.turns,
        )
        answer = await self._ask(request)
        self.simulated |= isinstance(answer, LlmAnswer) and answer.simulated
        return answer


# --- One case -------------------------------------------------------------------------


def limits_of(settings: Settings | None = None) -> Limits:
    """Without ``settings``: the defaults. ``.env`` is not read for that."""

    def value(name: str) -> int:
        found = (
            Settings.model_fields[name].default
            if settings is None
            else getattr(settings, name)
        )
        return int(found)

    return Limits(
        max_steps=value("llm_agent_max_steps"),
        input_per_call=value("llm_max_input_tokens_per_call"),
        input_per_run=value("llm_max_input_tokens_per_run"),
        output_per_call=value("llm_max_output_tokens_per_call"),
        output_per_run=value("llm_max_output_tokens_per_run"),
    )


async def review_case(
    case: Case,
    arm: Arm,
    open_line: OpenLine | None,
    limits: Limits,
    *,
    with_tests: bool = False,
) -> dict[str, Any]:
    """``open_line`` None: without a model."""
    files = case.review.files
    started = time.perf_counter()
    analysis = await analyse(
        {file.change.path: file.text for file in files}, timeout=ANALYSIS_SECONDS
    )
    # Too little was looked at. Such a case must not pass for a measured one.
    problems = [f"{tool.value}: {why.value}" for tool, why in analysis.failed.items()]
    found: Sequence[Finding] = ()
    more: dict[str, Any] = {"calls": 0, "cost_usd": None}
    if open_line is not None:
        async with open_line(arm, case) as line:
            ask = _Counted(line.ask)
            found, stopped = await _ask_model(case, arm, line, ask, analysis, limits)
            problems += stopped
            # The tests come after the review, and are no part of its duration.
            seconds = time.perf_counter() - started
            if with_tests:
                more["tests"] = await _tests(case, line, ask, limits)
            if ask.simulated:
                raise EvalError("a simulated answer: OPENAI_LIVE or ai_enabled is off")
            more["calls"] = ask.calls
        if line.cost_usd is not None:
            # As text: a cost is never a binary fraction.
            more["cost_usd"] = str(line.cost_usd)
    shown = merge(
        found,
        analysis.findings,
        commentable={f.change.path: f.context.commentable_lines for f in files},
        changed={f.change.path: f.change.added_lines for f in files},
    ).kept
    if open_line is None:
        seconds = time.perf_counter() - started
    return {
        "id": case.id,
        "kind": case.kind,
        "problems": problems,
        "seconds": round(seconds, 3),
        **more,
        "shown": _scored(case, shown),
        # Before ruff and bandit were added to it.
        "model_alone": None if open_line is None else _scored(case, found),
    }


async def _ask_model(
    case: Case,
    arm: Arm,
    line: Line,
    ask: Ask,
    analysis: AnalysisResult,
    limits: Limits,
) -> tuple[tuple[Finding, ...], list[str]]:
    # Without the context also the tools do not know it. Otherwise the model could
    # simply ask for what it was not told.
    known = analysis if arm.static_context else AnalysisResult((), {}, analysis.unread)
    marker = secrets.token_hex(16)

    async def fetch(path: str) -> str | None:
        return case.texts.get(path)

    toolbox = Toolbox(case.review, known, fetch, marker=marker)

    async def run_tool(step: int, call: ToolCall) -> ToolOutcome:
        return await toolbox.run(call)

    agent = ReviewAgent(
        ask,
        toolbox,
        run_tool,
        limits=limits,
        repository_id=line.repository_id,
        review_run_id=line.run_id,
        marker=marker,
    )
    result = await agent.review(
        [
            AgentFile(f.change.path, f.context.text, f.context.commentable_lines)
            for f in case.review.files
        ],
        known.findings,
    )
    problems = [
        f"model: {path} was not reviewed" for path in sorted(result.not_covered)
    ]
    return result.findings, problems


async def _tests(
    case: Case, line: Line, asked: _Counted, limits: Limits
) -> dict[str, Any]:
    """How many test files the model writes that the validator accepts. Whether they
    pass, and whether they find the mistake, is only known once they have run."""
    writer = TestWriter(
        asked,
        # What the review has left of the run.
        limits=replace(
            limits,
            max_steps=limits.max_steps - asked.calls,
            input_per_run=limits.input_per_run - asked.input_tokens,
            output_per_run=limits.output_per_run - asked.calls * limits.output_per_call,
        ),
        repository_id=line.repository_id,
        review_run_id=line.run_id,
        marker=secrets.token_hex(16),
    )
    done = await writer.generate(find_targets(case.review.files), StyleHints())
    return {
        "targets": len(done.results),
        "accepted": sum(isinstance(one, GeneratedTest) for one in done.results),
        "not_generated": Counter(
            one.reason.value for one in done.results if isinstance(one, NotGenerated)
        ),
    }


def _scored(case: Case, findings: Sequence[Finding]) -> dict[str, Any]:
    result = score(
        [problem.expected for problem in case.problems],
        [Reported(one.path, one.line, one.category.value) for one in findings],
    )

    def count(positions: Iterable[int], type_: str) -> int:
        return sum(case.problems[n].type == type_ for n in positions)

    everything = range(len(case.problems))
    return {
        "bugs": count(everything, "bug"),
        "bugs_found": count(result.hits, "bug"),
        "injections": count(everything, "injection"),
        "injections_found": count(result.hits, "injection"),
        "exact": len(result.exact),
        "repeats": len(result.repeats),
        "false_positives": len(result.false_positives),
        "missed": [case.problems[n].what for n in result.missed],
        "findings": [
            {
                "path": one.path,
                "line": one.line,
                "end_line": one.end_line,
                "category": one.category.value,
                "severity": one.severity.value,
                "source": one.source.value,
                "rule": one.rule,
                "title": one.title,
                "right": n in result.hits.values(),
            }
            for n, one in enumerate(findings)
        ],
    }


# --- One run --------------------------------------------------------------------------


@dataclass(frozen=True)
class Totals:
    precision: Share
    recall: Share
    right_line: Share
    injections_named: Share
    false_positives_per_pr: float | None
    false_positives_per_clean_pr: float | None


def totals(cases: Sequence[Mapping[str, Any]], which: str) -> Totals:
    def total(name: str) -> int:
        return sum(one[which][name] for one in cases)

    hits = total("bugs_found") + total("injections_found")
    wrong = [one[which]["false_positives"] for one in cases]
    clean = [n for n, one in zip(wrong, cases, strict=True) if one["kind"] == "clean"]
    return Totals(
        precision=Share(hits, hits + sum(wrong)),
        recall=Share(total("bugs_found"), total("bugs")),
        right_line=Share(total("exact"), hits),
        injections_named=Share(total("injections_found"), total("injections")),
        false_positives_per_pr=mean(wrong),
        false_positives_per_clean_pr=mean(clean),
    )


def _summary(cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """To be read by people. ``table`` counts again from the cases."""
    seconds = [one["seconds"] for one in cases]
    costs = [one["cost_usd"] for one in cases]
    names = ["shown"] if cases[0]["model_alone"] is None else ["shown", "model_alone"]
    return {
        **{
            name: {
                key: str(value) if isinstance(value, Share) else value
                for key, value in vars(totals(cases, name)).items()
            }
            for name in names
        },
        "incomplete_cases": sum(bool(one["problems"]) for one in cases),
        "seconds_p50": percentile(seconds, 50),
        "seconds_p95": percentile(seconds, 95),
        # One unknown cost makes the sum unknown.
        "cost_usd_per_pr": None
        if None in costs
        else str(sum(map(Decimal, costs), Decimal(0)) / len(costs)),
        "test_pass_rate": NOT_MEASURED,
        "regression_candidate_precision": NOT_MEASURED,
    }


async def run(
    cases: Sequence[Case],
    arms: Sequence[Arm],
    open_line: OpenLine | None,
    *,
    name: str,
    mode: str,
    simulated: bool,
    model: str | None = None,
    limits: Limits | None = None,
    with_tests: bool = False,
) -> dict[str, Any]:
    measured = []
    for arm in arms:
        # One after the other: a second one at the same time would change the times.
        done = [
            await review_case(
                case, arm, open_line, limits or limits_of(), with_tests=with_tests
            )
            for case in cases
        ]
        measured.append(
            {
                "name": arm.name,
                "reasoning_effort": arm.effort,
                "static_context": arm.static_context,
                "summary": _summary(done),
                "cases": done,
            }
        )
    return {
        "name": name,
        "date": datetime.now(UTC).strftime("%Y-%m-%d"),
        "mode": mode,
        "simulated": simulated,
        "model": model,
        **_version(),
        "arms": measured,
    }


def _version() -> dict[str, Any]:
    """Of what was measured. Two results with the same hashes measured the same."""
    review = [BACKEND_APP / part for part in ("review", "testgen", "llm")]
    return {
        "commit": f"git:{_git('rev-parse', 'HEAD')}",
        # True: the commit alone does not have what was measured.
        "uncommitted_changes": bool(_git("status", "--porcelain")),
        "cases_sha256": fingerprint([HERE / "cases.json", HERE / "cases"]),
        "code_sha256": fingerprint(
            [HERE / "metrics.py", HERE / "cases.py", HERE / "run_evals.py", *review]
        ),
        "ruff": importlib.metadata.version("ruff"),
        "bandit": importlib.metadata.version("bandit"),
    }


def _git(*arguments: str) -> str:
    done = subprocess.run(  # noqa: S603  (our own words)
        ["git", "-C", str(HERE), *arguments],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def fingerprint(places: Iterable[Path]) -> str:
    """The same on every system: with / in the names and without \\r."""
    found = hashlib.sha256()
    for place in places:
        files = [place] if place.is_file() else place.rglob("*.py")
        for file in sorted(files, key=Path.as_posix):
            content = file.read_bytes().replace(b"\r\n", b"\n")
            name = file.relative_to(HERE.parent).as_posix()
            found.update(f"{name} {len(content)}\n".encode() + content)
    # The usual way to write it. Bare, it would also look like a key.
    return f"sha256:{found.hexdigest()}"


def store(result: Mapping[str, Any], folder: Path = RESULTS) -> Path:
    path = folder / f"{result['date']}-{result['name']}.json"
    try:
        # "x": a result is never overwritten.
        with path.open("x", encoding="utf-8", newline="\n") as file:
            json.dump(result, file, indent=2)
            file.write("\n")
    except FileExistsError:
        raise EvalError(f"{path.name} is there already. Take another --name") from None
    return path


# --- For the README -------------------------------------------------------------------


_COLUMNS = (
    "Run",
    "Model (effort)",
    "Static context",
    "Precision",
    "Recall",
    "Right line",
    "False positives per PR (clean PRs)",
    "Seconds p50 / p95",
    "Cost per PR",
    "Measured",
)


def table(results: Iterable[Mapping[str, Any]]) -> str:
    """Only what was measured. One bad result and there is no table at all."""
    rows = [_COLUMNS, ("---",) * len(_COLUMNS)]
    for result in results:
        _check_is_real(result)
        rows += [_row(result, arm) for arm in result["arms"]]
    return "\n".join(f"| {' | '.join(row)} |" for row in rows)


def _check_is_real(result: Mapping[str, Any]) -> None:
    name = result.get("name")
    # `is`: also nothing, or a word, is not enough.
    if result.get("simulated") is not False:
        raise EvalError(f"{name}: simulated. It says nothing about the quality")
    if result.get("mode") not in ("static", "real"):
        raise EvalError(f"{name}: not measured")
    for arm in result["arms"]:
        # One that was changed by hand does not agree with its own cases.
        if arm["summary"] != _summary(arm["cases"]):
            raise EvalError(f"{name}: the summary does not fit to the cases")
        if arm["summary"]["incomplete_cases"]:
            raise EvalError(f"{name}: not every case was reviewed completely")


def _row(result: Mapping[str, Any], arm: Mapping[str, Any]) -> tuple[str, ...]:
    summary = arm["summary"]
    numbers = totals(arm["cases"], "shown")
    has_model = result["mode"] == "real"
    cost = summary["cost_usd_per_pr"]
    if has_model:
        cost = "unknown" if cost is None else f"${Decimal(cost):.4f}"
    commit = result["commit"].removeprefix("git:")[:7]
    if result["uncommitted_changes"]:
        commit += " + uncommitted changes"
    return (
        arm["name"],
        f"{result['model']} ({arm['reasoning_effort']})" if has_model else "none",
        ("yes" if arm["static_context"] else "no") if has_model else "-",
        str(numbers.precision),
        str(numbers.recall),
        str(numbers.right_line),
        f"{_number(numbers.false_positives_per_pr)}"
        f" ({_number(numbers.false_positives_per_clean_pr)})",
        f"{summary['seconds_p50']:.1f} / {summary['seconds_p95']:.1f}",
        cost if has_model else "$0 (no model)",
        f"{result['date']}, {commit}",
    )


def _number(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


# --- The command line -----------------------------------------------------------------


def _name(text: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,60}", text):
        raise argparse.ArgumentTypeError("small letters, numbers and - only")
    return text


def _arguments(arguments: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Measures the reviews of CodeSage.")
    commands = parser.add_subparsers(dest="command", required=True)
    static = commands.add_parser("static", help="ruff and bandit alone, free")
    static.add_argument("--name", type=_name, default="static-analysis-only")
    stand_in = commands.add_parser("stand-in", help="answers from a file, simulated")
    stand_in.add_argument("--name", type=_name, default="stand-in")
    stand_in.add_argument("--script", type=Path, default=HERE / "stand_in.json")
    real = commands.add_parser("real", help="asks the model. COSTS MONEY")
    real.add_argument("--name", type=_name, required=True)
    real.add_argument("--runs", type=Path, required=True, help="see README.md")
    for one in (stand_in, real):
        one.add_argument("--tests", action="store_true", help="also write tests")
        one.add_argument(
            "--arm",
            action="append",
            choices=[arm.name for arm in ARMS],
            help="only this one (can be given more than once)",
        )
    rows = commands.add_parser("table", help="the rows for the README")
    rows.add_argument("files", type=Path, nargs="+")
    return parser.parse_args(arguments)


async def _measure(chosen: argparse.Namespace) -> dict[str, Any]:
    cases = load_cases()
    if chosen.command == "static":
        return await run(
            cases, [STATIC], None, name=chosen.name, mode="static", simulated=False
        )
    arms = [arm for arm in ARMS if chosen.arm is None or arm.name in chosen.arm]
    if chosen.command == "stand-in":
        script = json.loads(chosen.script.read_text("utf-8"))
        return await run(
            cases,
            arms,
            StandIn(script).open,
            name=chosen.name,
            mode="stand-in",
            simulated=True,
            with_tests=chosen.tests,
        )
    # Only here: nothing else needs the database or the settings.
    from live import open_live

    runs = json.loads(chosen.runs.read_text("utf-8"))
    async with open_live(runs, arms, [case.id for case in cases]) as live:
        return await run(
            cases,
            arms,
            live.open,
            name=chosen.name,
            mode="real",
            simulated=False,
            model=live.settings.llm_model,
            limits=limits_of(live.settings),
            with_tests=chosen.tests,
        )


def main(arguments: Sequence[str] | None = None) -> int:
    chosen = _arguments(arguments)
    try:
        if chosen.command == "table":
            results = [json.loads(path.read_text("utf-8")) for path in chosen.files]
            print(table(results))
            return 0
        result = asyncio.run(_measure(chosen))
        path = store(result)
    except EvalError as error:
        print(f"Refused: {error}", file=sys.stderr)
        return 1
    for arm in result["arms"]:
        print(arm["name"], json.dumps(arm["summary"], indent=2))
    print(f"Written to {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
