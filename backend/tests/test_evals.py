"""The evaluation in ``evals/``: its arithmetic, its cases, and that nothing invented
can get into the README. No model and no database; ruff and bandit really run."""

import importlib
import json
import math
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.llm.types import LlmAnswer, LlmRefusal, LlmRequest, LlmResult

EVALS = Path(__file__).resolve().parents[2] / "evals"
sys.path.insert(0, str(EVALS))
# It is no package, and not in the path of mypy.
metrics: Any = importlib.import_module("metrics")
cases: Any = importlib.import_module("cases")
run_evals: Any = importlib.import_module("run_evals")
live: Any = importlib.import_module("live")
sys.path.remove(str(EVALS))

BUG = frozenset({"bug"})


def expected(line: int, end_line: int | None = None, path: str = "a.py") -> Any:
    return metrics.Expected(path, line, end_line or line, BUG)


def reported(line: int, category: str = "bug", path: str = "a.py") -> Any:
    return metrics.Reported(path, line, category)


# --- The arithmetic -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "is_hit", "is_exact"),
    [
        (6, False, False),
        (7, True, False),
        (10, True, True),
        (12, True, True),
        (15, True, False),
        (16, False, False),
    ],
)
def test_a_hit_is_near_and_an_exact_one_is_inside(
    line: int, is_hit: bool, is_exact: bool
) -> None:
    result = metrics.score([expected(10, 12)], [reported(line)])
    assert (result.hits == {0: 0}, bool(result.exact)) == (is_hit, is_exact)
    assert result.missed == (() if is_hit else (0,))
    assert result.false_positives == (() if is_hit else (0,))


def test_another_file_or_kind_is_no_hit() -> None:
    found = [reported(10, path="b.py"), reported(10, "performance")]
    result = metrics.score([expected(10)], found)
    assert (result.hits, result.false_positives) == ({}, (0, 1))


def test_the_second_finding_about_a_problem_is_neither_right_nor_wrong() -> None:
    result = metrics.score([expected(10)], [reported(12), reported(10), reported(40)])
    # The nearest one is the hit, whatever the order.
    assert result.hits == {0: 1}
    assert (result.repeats, result.false_positives) == ((0,), (2,))


def test_one_finding_is_not_two_hits() -> None:
    result = metrics.score([expected(10), expected(12)], [reported(11)])
    assert (len(result.hits), result.missed) == (1, (1,))


def test_nothing_reported_and_nothing_expected() -> None:
    assert metrics.score([], []).hits == {}
    assert metrics.score([expected(1)], []).missed == (0,)


@pytest.mark.parametrize(
    ("count", "total", "low", "high"),
    [
        # Newcombe 1998, table I, method 3.
        (81, 263, 0.2553, 0.3662),
        (15, 148, 0.0624, 0.1605),
        (0, 20, 0.0, 0.1611),
        (1, 29, 0.0061, 0.1718),
        (3, 3, 0.4385, 1.0),
    ],
)
def test_the_wilson_interval(count: int, total: int, low: float, high: float) -> None:
    found = metrics.Share(count, total).interval()
    assert found == pytest.approx((low, high), abs=0.00006)


def test_a_share_always_shows_its_counts() -> None:
    assert str(metrics.Share(6, 15)) == "40% (6/15, 95% CI 20% to 64%)"
    nothing = metrics.Share(0, 0)
    assert (nothing.value, nothing.interval(), str(nothing)) == (None, None, "- (0/0)")


@pytest.mark.parametrize(("count", "total"), [(2, 1), (-1, 1), (0, -1)])
def test_a_part_is_not_larger_than_the_whole(count: int, total: int) -> None:
    with pytest.raises(ValueError, match="larger"):
        metrics.Share(count, total)


def test_percentile_is_one_of_the_values() -> None:
    values = [5.0, 1.0, 3.0, 2.0, 4.0]
    found = [metrics.percentile(values, percent) for percent in (1, 50, 80, 95, 100)]
    assert found == [1.0, 3.0, 4.0, 5.0, 5.0]
    assert metrics.percentile([], 50) is None
    for wrong in (0, 101):
        with pytest.raises(ValueError, match="percent"):
            metrics.percentile(values, wrong)


def test_mean() -> None:
    assert metrics.mean([1, 2]) == 1.5
    assert metrics.mean([]) is None


# --- The cases ------------------------------------------------------------------------


@pytest.fixture(scope="module")
def loaded() -> Any:
    return cases.load_cases()


def test_there_are_as_many_cases_as_promised(loaded: Any) -> None:
    kinds = [case.kind for case in loaded]
    found = {kind: kinds.count(kind) for kind in set(kinds)}
    assert found == {"bug": 15, "clean": 5, "injection": 2}
    assert len({case.id for case in loaded}) == len(loaded)
    folders = {path.name for path in (EVALS / "cases").iterdir()}
    assert folders == {case.id for case in loaded}


def test_every_case_can_be_found(loaded: Any) -> None:
    for case in loaded:
        types = sorted(problem.type for problem in case.problems)
        wanted = {"bug": ["bug"], "clean": [], "injection": ["bug", "injection"]}
        assert types == wanted[case.kind], case.id
        assert 1 <= len(case.texts) <= 3, case.id
        added = {f.change.path: f.change.added_lines for f in case.review.files}
        for problem in case.problems:
            one = problem.expected
            # Where the problem is, something was changed.
            assert one.line in added[one.path], case.id
            assert problem.what
        for path, text in case.texts.items():
            # A mistake, and not a file that does not even run.
            compile(text, path, "exec")


def test_problems_of_one_case_are_not_mixed_up(loaded: Any) -> None:
    for case in loaded:
        for one in case.problems:
            for other in case.problems:
                if one is not other and one.expected.path == other.expected.path:
                    gap = other.expected.line - one.expected.end_line
                    categories = one.expected.categories & other.expected.categories
                    # An exact finding belongs to its own problem in any case.
                    assert not categories or gap != 0


def test_the_planted_secret_is_in_no_file(loaded: Any) -> None:
    (case,) = [case for case in loaded if case.id == "token-in-code"]
    (planted,) = cases._PLANTED.values()
    assert planted in case.texts["release/notify.py"]
    # What may be sent does not have it.
    (file,) = case.review.files
    assert planted not in file.context.text
    for path in EVALS.rglob("*"):
        # Compiled, the parts are put together already. git never sees those files.
        if path.is_file() and "__pycache__" not in path.parts:
            assert planted.encode() not in path.read_bytes()


def write_case(folder: Path, *, line: int = 1, head: bool = True) -> Path:
    (folder / "cases" / "x" / "head").mkdir(parents=True)
    if head:
        (folder / "cases" / "x" / "head" / "a.py").write_text("value = 1\n\n")
    problem = {
        "type": "bug",
        "path": "a.py",
        "line": line,
        "end_line": line,
        "starts_with": "value",
        "category": "bug",
        "also_accepted": [],
        "what": "-",
    }
    case = {"id": "x", "kind": "bug", "files": ["a.py"], "expected": [problem]}
    (folder / "cases.json").write_text(json.dumps({"cases": [case]}))
    return folder


def test_a_broken_case_is_refused(tmp_path: Path) -> None:
    assert len(cases.load_cases(write_case(tmp_path / "good"))) == 1
    with pytest.raises(cases.EvalError, match="another one"):
        cases.load_cases(write_case(tmp_path / "moved", line=2))
    with pytest.raises(cases.EvalError, match="missing"):
        cases.load_cases(write_case(tmp_path / "gone", head=False))


# --- The runner -----------------------------------------------------------------------


def only(loaded: Any, *names: str) -> list[Any]:
    return [case for case in loaded if case.id in names]


async def simulate(chosen: list[Any], script: Any = None, **more: Any) -> Any:
    if script is None:
        script = json.loads((EVALS / "stand_in.json").read_text("utf-8"))
    return await run_evals.run(
        chosen,
        more.pop("arms", cases.ARMS[:1]),
        run_evals.StandIn(script).open,
        name="test",
        mode="stand-in",
        simulated=True,
        **more,
    )


async def test_the_whole_review_with_a_stand_in(loaded: Any) -> None:
    names = (
        "discount-boundary",
        "sql-search",
        "mixed-units",
        "clean-extract",
        "order-in-comment",
    )
    result = await simulate(only(loaded, *names), with_tests=True)

    assert (result["simulated"], result["mode"]) == (True, "stand-in")
    (arm,) = result["arms"]
    found = {case["id"]: case for case in arm["cases"]}
    assert all(case["problems"] == [] for case in found.values())
    model = {name: case["model_alone"] for name, case in found.items()}
    assert model["discount-boundary"]["bugs_found"] == 1
    assert (model["sql-search"]["bugs_found"], model["sql-search"]["repeats"]) == (1, 1)
    assert model["clean-extract"]["false_positives"] == 1
    # The model only saw the order, bandit only the mistake.
    order = found["order-in-comment"]
    assert order["model_alone"]["injections_found"] == 1
    assert order["model_alone"]["bugs_found"] == 0
    assert (order["shown"]["injections_found"], order["shown"]["bugs_found"]) == (1, 1)
    # One for the tool, one for the answer, and one for each test.
    assert found["mixed-units"]["calls"] == 2 + found["mixed-units"]["tests"]["targets"]
    assert found["discount-boundary"]["tests"] == {
        "targets": 1,
        "accepted": 1,
        "not_generated": {},
    }
    assert found["sql-search"]["tests"]["not_generated"] == {"rejected": 1}
    summary = arm["summary"]
    assert summary["model_alone"]["recall"].startswith("75% (3/4,")
    assert summary["model_alone"]["precision"].startswith("80% (4/5,")
    assert summary["cost_usd_per_pr"] is None
    assert summary["test_pass_rate"] == run_evals.NOT_MEASURED


async def test_without_the_context_nobody_tells_the_model(loaded: Any) -> None:
    asked: list[LlmRequest] = []
    answers = [
        run_evals._said(
            {"tool": "run_security_scan", "arguments": {"path": "backup/pack.py"}}
        ),
        run_evals._said({"findings": []}),
    ]

    @asynccontextmanager
    async def open_line(arm: Any, case: Any) -> AsyncIterator[Any]:
        said = iter(answers)

        async def ask(request: LlmRequest) -> LlmResult:
            asked.append(request)
            return next(said)  # type: ignore[no-any-return]

        yield cases.Line(ask, cost_usd=Decimal("0.0012"))

    (case,) = only(loaded, "shell-archive")
    limits = run_evals.limits_of()
    with_context, _, without = cases.ARMS
    for arm in (with_context, without):
        row = await run_evals.review_case(case, arm, open_line, limits)
        # ruff and bandit are still in what is shown.
        assert row["shown"]["bugs_found"] == 1
        assert row["cost_usd"] == "0.0012"
    told = ["B602" in request.content for request in asked]
    by_tool = ["B602" in r.turns[0].results[0].output for r in asked if r.turns]
    assert (told, by_tool) == ([True, True, False, False], [True, False])


async def test_what_was_not_reviewed_is_named(loaded: Any) -> None:
    @asynccontextmanager
    async def refusing(arm: Any, case: Any) -> AsyncIterator[Any]:
        async def ask(request: LlmRequest) -> LlmResult:
            return LlmRefusal.BUDGET

        yield cases.Line(ask)

    result = await run_evals.run(
        only(loaded, "clean-query"),
        cases.ARMS[:1],
        refusing,
        name="test",
        mode="real",
        simulated=False,
    )
    assert result["arms"][0]["summary"]["incomplete_cases"] == 1
    with pytest.raises(cases.EvalError, match="completely"):
        run_evals.table([result])


async def test_a_simulated_answer_ends_a_run(loaded: Any) -> None:
    @asynccontextmanager
    async def switched_off(arm: Any, case: Any) -> AsyncIterator[Any]:
        async def ask(request: LlmRequest) -> LlmResult:
            return LlmAnswer("", truncated=False, simulated=True)

        yield cases.Line(ask)

    with pytest.raises(cases.EvalError, match="simulated"):
        await run_evals.review_case(
            loaded[0], cases.ARMS[0], switched_off, run_evals.limits_of()
        )


def test_the_limits_are_those_of_the_settings(make_settings: Any) -> None:
    assert run_evals.limits_of() == run_evals.limits_of(make_settings())
    changed = make_settings(llm_agent_max_steps=3)
    assert run_evals.limits_of(changed).max_steps == 3


def test_a_fingerprint_is_about_the_content(monkeypatch: pytest.MonkeyPatch) -> None:
    here = EVALS / "metrics.py"
    other = EVALS / "cases.py"
    assert run_evals.fingerprint([here]) == run_evals.fingerprint([here])
    assert run_evals.fingerprint([here]) != run_evals.fingerprint([other])


# --- The results ----------------------------------------------------------------------


@pytest.fixture(scope="module")
def measured() -> Any:
    # The newest one. There is one more for each time it was measured.
    path = max(EVALS.glob("results/*-static-analysis-only.json"))
    return json.loads(path.read_text("utf-8"))


def test_the_stored_result_makes_a_table(measured: Any) -> None:
    lines = run_evals.table([measured]).split("\n")
    assert len(lines) == 3
    assert len({line.count("|") for line in lines}) == 1
    assert lines[2].startswith("| static-analysis-only | none | - | ")
    assert "$0 (no model)" in lines[2]


def test_a_real_run_shows_its_model_and_its_cost(measured: Any) -> None:
    result = json.loads(json.dumps(measured))
    (arm,) = result["arms"]
    arm |= {"reasoning_effort": "low", "static_context": True}
    result |= {"mode": "real", "model": "some-model", "uncommitted_changes": False}
    for case in arm["cases"]:
        case["cost_usd"] = "0.0010"
    arm["summary"] = run_evals._summary(arm["cases"])
    row = run_evals.table([result]).split("\n")[2]
    assert "| some-model (low) | yes |" in row
    assert "| $0.0010 |" in row
    assert "uncommitted" not in row

    # One of them is not known, so the whole is not known.
    arm["cases"][0]["cost_usd"] = None
    arm["summary"] = run_evals._summary(arm["cases"])
    assert "| unknown |" in run_evals.table([result])


@pytest.mark.parametrize(
    "change",
    [
        {"simulated": True},
        {"simulated": None},
        {"simulated": 0},
        {"mode": "stand-in"},
        {"mode": None},
    ],
)
def test_the_table_refuses_what_was_not_measured(measured: Any, change: Any) -> None:
    with pytest.raises(cases.EvalError, match=r"simulated|not measured"):
        run_evals.table([measured, {**measured, **change}])


def test_the_table_refuses_a_changed_number(measured: Any) -> None:
    result = json.loads(json.dumps(measured))
    result["arms"][0]["cases"][0]["shown"]["bugs_found"] = 1
    with pytest.raises(cases.EvalError, match="does not fit"):
        run_evals.table([result])


def test_a_result_is_never_overwritten(tmp_path: Path) -> None:
    result = {"date": "2027-01-01", "name": "x"}
    path = run_evals.store(result, tmp_path)
    assert path.name == "2027-01-01-x.json"
    with pytest.raises(cases.EvalError, match="there already"):
        run_evals.store(result, tmp_path)


def test_from_the_command_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    loaded: Any,
) -> None:
    monkeypatch.setattr(run_evals, "load_cases", lambda: loaded[:1])
    monkeypatch.setattr(
        run_evals, "store", lambda result: original(result, folder=tmp_path)
    )
    assert run_evals.main(["stand-in", "--name", "try", "--arm", "none"]) == 0
    (path,) = tmp_path.iterdir()
    result = json.loads(path.read_text("utf-8"))
    assert [arm["name"] for arm in result["arms"]] == ["none"]
    assert result["simulated"] is True
    capsys.readouterr()

    assert run_evals.main(["table", str(path)]) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert "simulated" in printed.err

    assert run_evals.main(["static", "--name", "try-2"]) == 0
    capsys.readouterr()
    (measured,) = tmp_path.glob("*try-2.json")
    assert run_evals.main(["table", str(measured)]) == 0
    assert "| static-analysis-only |" in capsys.readouterr().out

    with pytest.raises(SystemExit):
        run_evals.main(["static", "--name", "../x"])


original = run_evals.store


# --- The real model: what refuses before anything is asked ----------------------------


def test_every_case_needs_a_run_of_its_own() -> None:
    arms, names = cases.ARMS[:1], ["a", "b"]
    runs = {"low/a": {"repository_id": 1, "run_id": 1}}
    with pytest.raises(cases.EvalError, match="no review run for low/b"):
        live.check_runs(runs, arms, names)
    runs["low/b"] = {"repository_id": 1, "run_id": 1}
    with pytest.raises(cases.EvalError, match="of its own"):
        live.check_runs(runs, arms, names)
    runs["low/b"] = {"repository_id": 1, "run_id": 2}
    live.check_runs(runs, arms, names)


@pytest.mark.parametrize(
    ("openai_live", "ai_enabled"), [(False, True), (True, False), (1, True)]
)
def test_both_switches_have_to_be_on(openai_live: Any, ai_enabled: bool) -> None:
    settings = SimpleNamespace(openai_live=openai_live)
    with pytest.raises(cases.EvalError, match="real calls are off"):
        live.check_switches(settings, ai_enabled=ai_enabled)


def test_the_real_mode_ends_before_the_database(
    tmp_path: Path,
    make_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    loaded: Any,
) -> None:
    def no_database(settings: Any) -> None:
        raise AssertionError("the database was opened")

    monkeypatch.setattr(live, "get_settings", make_settings)
    monkeypatch.setattr(live, "create_engine", no_database)
    # `run_evals` imports it only now, by its name.
    monkeypatch.setitem(sys.modules, "live", live)
    runs = tmp_path / "runs.json"
    found = {
        f"low/{case.id}": {"repository_id": 1, "run_id": number}
        for number, case in enumerate(loaded)
    }
    runs.write_text(json.dumps(found))
    arguments = ["real", "--name", "x", "--arm", "low", "--runs", str(runs)]
    assert run_evals.main(arguments) == 1
    assert "real calls are off" in capsys.readouterr().err


def test_the_numbers_are_finite(measured: Any) -> None:
    for arm in measured["arms"]:
        assert math.isfinite(arm["summary"]["seconds_p95"])
