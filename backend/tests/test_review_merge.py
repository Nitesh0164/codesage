"""One list out of the findings of the model and of the tools."""

import random
from dataclasses import replace
from typing import Any

import pytest

from app.review.findings import Category, Finding, Severity, Source
from app.review.merge import (
    MAX_FINDINGS,
    MAX_SAME_PLACE_LINES,
    MIN_CONFIDENCE,
    Dropped,
    Merged,
    fingerprint,
    merge,
)

PATH = "app/x.py"
ALL = frozenset(range(1, 101))


def _model(**changes: Any) -> Finding:
    values: dict[str, Any] = {
        "path": PATH,
        "line": 10,
        "end_line": 10,
        "severity": Severity.MEDIUM,
        "category": Category.BUG,
        "source": Source.MODEL,
        "confidence": 0.8,
        "title": "Wrong name",
        "message": "The model says it.",
        **changes,
    }
    return Finding(**values)


def _tool(**changes: Any) -> Finding:
    values = {
        "source": Source.RUFF,
        "rule": "F821",
        "title": "Undefined name",
        "message": "The tool says it.",
        **changes,
    }
    return _model(**values)


def _merge(
    model: list[Finding],
    tools: list[Finding],
    *,
    commentable: frozenset[int] = ALL,
    changed: frozenset[int] = ALL,
) -> Merged:
    return merge(model, tools, commentable={PATH: commentable}, changed={PATH: changed})


def test_nothing_from_nothing() -> None:
    assert _merge([], []) == Merged((), _merge([], []).dropped)
    assert dict(_merge([], []).dropped) == {}


# --- Lines ----------------------------------------------------------------------------


def test_the_model_may_speak_about_a_shown_line_a_tool_only_about_a_changed_one() -> (
    None
):
    shown, changed = frozenset({9, 10, 11}), frozenset({10})

    result = _merge(
        [_model(line=9, end_line=9), _model(line=12, end_line=12)],
        [_tool(), _tool(line=11, end_line=11), _tool(line=50, end_line=50)],
        commentable=shown,
        changed=changed,
    )

    assert {(f.source, f.line) for f in result.kept} == {
        (Source.MODEL, 9),
        (Source.RUFF, 10),
    }
    assert result.dropped == {Dropped.NOT_IN_DIFF: 3}


def test_a_file_that_is_not_in_the_diff() -> None:
    result = _merge([_model(path="b.py")], [_tool(path="b.py")])
    assert (result.kept, result.dropped[Dropped.NOT_IN_DIFF]) == ((), 2)


def test_a_range_ends_where_the_diff_ends_and_then_has_no_suggestion() -> None:
    finding = _model(line=10, end_line=14, suggestion="x = 1")
    assert _merge([finding], []).kept == (finding,)

    [cut] = _merge([finding], [], commentable=frozenset({10, 11, 13, 14})).kept
    assert cut == replace(finding, end_line=11, suggestion=None)
    # A range that goes backwards is one line.
    [turned] = _merge([replace(finding, end_line=3)], []).kept
    assert (turned.line, turned.end_line) == (10, 10)


# --- The same thing twice -------------------------------------------------------------


def test_the_text_of_the_model_with_the_rule_of_the_tool() -> None:
    model = _model(line=8, end_line=12, suggestion="x = 1", confidence=0.5)
    tool = _tool(severity=Severity.HIGH, confidence=0.9)

    result = _merge([model], [tool])

    # 0.5 alone is not enough. But two say it.
    assert result.kept == (
        replace(model, severity=Severity.HIGH, confidence=0.9, rule="F821"),
    )
    assert result.dropped == {Dropped.DUPLICATE: 1}


def test_the_higher_values_stay_if_they_are_those_of_the_model() -> None:
    model = _model(severity=Severity.CRITICAL, confidence=0.95)
    [kept] = _merge([model], [_tool(severity=Severity.LOW, confidence=0.4)]).kept
    assert kept == replace(model, rule="F821")


@pytest.mark.parametrize(
    "tool",
    [
        {"category": Category.SECURITY},
        {"line": 9, "end_line": 9},
        {"line": 13, "end_line": 13},
    ],
)
def test_another_matter_or_another_place_stays(tool: dict[str, Any]) -> None:
    assert len(_merge([_model(end_line=12)], [_tool(**tool)]).kept) == 2


def test_a_finding_about_a_whole_block_does_not_swallow_a_tool() -> None:
    block = _model(line=10, end_line=10 + MAX_SAME_PLACE_LINES)
    assert len(_merge([block], [_tool()]).kept) == 2
    smaller = replace(block, end_line=block.end_line - 1)
    assert len(_merge([smaller], [_tool()]).kept) == 1


def test_a_second_rule_in_the_same_place_is_another_matter() -> None:
    result = _merge([_model(end_line=12)], [_tool(), _tool(rule="B006")])
    assert sorted(str(f.rule) for f in result.kept) == ["B006", "F821"]
    # The same rule on the next line is not.
    again = _tool(line=11, end_line=11)
    assert len(_merge([_model(end_line=12)], [_tool(), again]).kept) == 1


def test_of_two_places_the_nearest_gets_it() -> None:
    far = _model(line=6, end_line=12, title="Far")
    near = _model(line=9, end_line=12, title="Near")
    kept = _merge([far, near], [_tool()]).kept
    assert {(f.title, f.rule) for f in kept} == {("Far", None), ("Near", "F821")}


def test_the_model_says_the_same_twice() -> None:
    better = _model(line=10, end_line=12, confidence=0.9, title="Wrong  NAME!")
    worse = _model(line=12, end_line=12)
    elsewhere = _model(line=13, end_line=13)
    other = _model(title="Something else")

    result = _merge([worse, other, elsewhere, better], [])

    assert set(result.kept) == {better, elsewhere, other}
    assert result.dropped == {Dropped.DUPLICATE: 1}


def test_a_tool_says_the_same_twice() -> None:
    result = _merge([], [_tool(), _tool(), _tool(source=Source.BANDIT)])
    assert len(result.kept) == 2


# --- What is shown --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("confidence", "is_kept"),
    [(MIN_CONFIDENCE, True), (0.599, False), (float("nan"), False), (-1.0, False)],
)
def test_only_what_is_sure_enough(confidence: float, is_kept: bool) -> None:
    result = _merge([_model(confidence=confidence)], [])
    assert bool(result.kept) is is_kept
    assert result.dropped[Dropped.LOW_CONFIDENCE] == (not is_kept)


def test_no_number_loses_against_one() -> None:
    [kept] = _merge([_model(confidence=float("nan"))], [_tool()]).kept
    assert kept.confidence == 0.8


def test_the_most_important_first_and_not_too_many() -> None:
    findings = [
        _model(line=5, end_line=5, severity=Severity.LOW, confidence=1.0),
        _model(line=4, end_line=4, severity=Severity.CRITICAL, confidence=0.7),
        _model(line=3, end_line=3, severity=Severity.CRITICAL, confidence=0.9),
        _model(line=2, end_line=2, severity=Severity.HIGH),
        _model(line=1, end_line=1, severity=Severity.HIGH),
    ]
    assert [f.line for f in _merge(findings, []).kept] == [3, 4, 1, 2, 5]

    many = [_model(line=line, end_line=line) for line in range(1, MAX_FINDINGS + 3)]
    result = _merge(many, findings[1:2])
    assert len(result.kept) == MAX_FINDINGS
    assert result.kept[0].severity is Severity.CRITICAL
    assert result.dropped[Dropped.TOO_MANY] == 2


def test_the_order_of_the_input_changes_nothing() -> None:
    random_ = random.Random(63)  # noqa: S311
    for _ in range(200):
        model = [
            _model(
                line=(line := random_.randrange(1, 12)),
                end_line=line + random_.randrange(4),
                severity=random_.choice(list(Severity)),
                confidence=random_.choice([0.5, 0.7, 0.9, float("nan")]),
                title=random_.choice(["a", "b"]),
            )
            for _ in range(8)
        ]
        tools = [
            _tool(
                line=(line := random_.randrange(1, 12)),
                end_line=line,
                rule=random_.choice(["F821", "B006"]),
            )
            for _ in range(8)
        ]
        first = _merge(model, tools)
        random_.shuffle(model)
        random_.shuffle(tools)
        second = _merge(model, tools)
        assert first == second
        assert len(first.kept) + first.dropped.total() == 16


# --- The fingerprint ------------------------------------------------------------------


def test_it_stays_when_the_line_moves() -> None:
    finding = _model()
    first = fingerprint(finding, "    return  nam")
    assert len(first) == 64
    moved = replace(finding, line=99, end_line=99, severity=Severity.LOW, message="x")
    assert fingerprint(moved, "\treturn nam\r") == first
    assert fingerprint(replace(finding, title="wrong   NAME."), "return nam") == first


@pytest.mark.parametrize(
    ("changes", "line"),
    [
        ({"path": "app/y.py"}, "a"),
        ({"rule": "F821"}, "a"),
        ({"title": "Another one"}, "a"),
        ({}, "b"),
    ],
)
def test_it_changes_with_the_matter(changes: dict[str, Any], line: str) -> None:
    assert fingerprint(_model(**changes), line) != fingerprint(_model(), "a")


def test_with_a_rule_the_words_do_not_count() -> None:
    one, other = _tool(title="a"), _tool(title="b", source=Source.MODEL)
    assert fingerprint(one, "x") == fingerprint(other, "x")


def test_the_parts_are_kept_apart_and_any_text_works() -> None:
    one = fingerprint(_model(path="a", title="b c"), "")
    assert one != fingerprint(_model(path="a b", title="c"), "")
    assert len(fingerprint(_model(), "\ud800\x00")) == 64
