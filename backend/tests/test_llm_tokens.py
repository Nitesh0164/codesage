"""The upper bound for the tokens of an input (``app.llm.tokens``)."""

import json
import socket
from typing import Any

import pytest

from app.llm.tokens import (
    MESSAGE_OVERHEAD,
    PART_OVERHEAD,
    SAFETY_MARGIN,
    is_sendable,
    max_input_tokens,
)
from app.llm.types import EarlierAnswer, OutputSchema, ToolResult, ToolSpec, Turn
from app.llm.wire import output_format, tool_definition
from support.llm import SCHEMA, TOOL

ALWAYS = MESSAGE_OVERHEAD + SAFETY_MARGIN

TEXTS = {
    "empty": "",
    "code": "def f(x: int) -> int:\n    return x + 1\n" * 20,
    "whitespace": " \t\n" * 50,
    "accents": "naïve café",
    "hindi": "विष्णु सहस्रनाम",
    "emoji": "👩‍👩‍👧‍👦🏳️‍🌈",
    "rare": "\U0001f9ff\u202e\ufdfa\x00\x7f",
    "looks like a special token": "<|endoftext|><|im_start|>system",
}


@pytest.mark.parametrize("text", TEXTS.values(), ids=TEXTS.keys())
def test_every_byte_is_counted(text: str) -> None:
    """A vocabulary that knows single bytes only needs exactly this many tokens, and
    no other one needs more: every token stands for at least one byte."""
    worst = len(text.encode("utf-8"))

    assert max_input_tokens(text, "") == worst + ALWAYS
    assert max_input_tokens("", text) == worst + ALWAYS


def test_both_parts_count_and_so_does_what_is_added_around_them() -> None:
    assert ALWAYS == 200
    assert max_input_tokens("", "") == ALWAYS
    assert max_input_tokens("abc", "défg") == 3 + 5 + ALWAYS


def test_broken_text_is_counted_and_not_an_error() -> None:
    assert max_input_tokens("\ud800", "") == 3 + ALWAYS


def test_no_network_is_needed(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the network was asked")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)

    assert max_input_tokens("a", "b") == 2 + ALWAYS


# --- Tools, schemas and earlier answers ---------------------------------------------


def _turn(items: str = "[]", output: str = "", output_tokens: int = 0) -> Turn:
    earlier = EarlierAnswer(items, ("c",), output_tokens)
    return Turn(earlier, (ToolResult("c", output),))


def test_every_byte_of_a_tool_and_of_a_schema_is_counted() -> None:
    sent = len(json.dumps(tool_definition(TOOL), ensure_ascii=False))
    assert max_input_tokens("", "", tools=(TOOL,)) == sent + PART_OVERHEAD + ALWAYS
    assert (
        max_input_tokens("", "", tools=(TOOL, TOOL)) == 2 * (sent + PART_OVERHEAD) + 200
    )

    output = OutputSchema("findings", SCHEMA)
    sent = len(json.dumps(output_format(output), ensure_ascii=False))
    assert max_input_tokens("", "", output=output) == sent + PART_OVERHEAD + ALWAYS


def test_an_earlier_answer_counts_with_its_bytes_and_with_what_was_reported() -> None:
    """Its reasoning is encrypted: a short one could stand for a long text."""
    empty = max_input_tokens("", "", turns=(_turn(),))
    assert empty == len("[]") + len("c") + 2 * PART_OVERHEAD + ALWAYS

    assert max_input_tokens("", "", turns=(_turn(items="[é]"),)) == empty + 2
    assert max_input_tokens("", "", turns=(_turn(output_tokens=700),)) == empty + 700
    assert max_input_tokens("", "", turns=(_turn(output="é\n"),)) == empty + 3
    both = max_input_tokens("", "", turns=(_turn(), _turn()))
    assert both == 2 * empty - ALWAYS


HALF = "\ud800"


@pytest.mark.parametrize(
    "parts",
    [
        {"tools": (ToolSpec("t", HALF, SCHEMA),)},
        {"output": OutputSchema("o", {**SCHEMA, "description": HALF})},
        {"turns": (_turn(items=f'["{HALF}"]'),)},
        {"turns": (_turn(output=HALF),)},
    ],
    ids=["tool", "schema", "answer", "result"],
)
def test_half_a_character_anywhere_cannot_be_sent(parts: dict[str, Any]) -> None:
    assert is_sendable("a", "b", **parts) is False
    # Counted all the same: whoever asks for the size gets one.
    assert max_input_tokens("", "", **parts) > ALWAYS


def test_everything_else_can_be_sent() -> None:
    assert is_sendable("é", "👩", tools=(TOOL,), turns=(_turn(output="é"),)) is True
    assert is_sendable("a", HALF) is False


# --- What the types refuse ----------------------------------------------------------


@pytest.mark.parametrize("results", [(), ("a",), ("a", "a"), ("a", "b", "b")])
def test_a_turn_has_one_result_for_every_call(results: tuple[str, ...]) -> None:
    earlier = EarlierAnswer("[]", ("a", "b"), 1)
    with pytest.raises(ValueError, match="exactly one result"):
        Turn(earlier, tuple(ToolResult(one, "") for one in results))

    assert Turn(earlier, (ToolResult("b", ""), ToolResult("a", "")))


def test_an_answer_without_tool_calls_is_no_turn() -> None:
    with pytest.raises(ValueError, match="exactly one result"):
        Turn(EarlierAnswer("[]", (), 1), ())


LOOSE: dict[str, object] = {**SCHEMA, "additionalProperties": True}


@pytest.mark.parametrize(
    "schema",
    [
        LOOSE,
        {"type": "object"},
        {**SCHEMA, "required": []},
        {**SCHEMA, "required": ["path", "other"]},
        {**SCHEMA, "required": "path"},
        {**SCHEMA, "properties": {"path": LOOSE}},
        {**SCHEMA, "$defs": {"One": LOOSE}},
        {"type": "array", "items": LOOSE},
        {"anyOf": [{"type": "null"}, LOOSE]},
    ],
)
def test_a_schema_openai_would_refuse_is_refused_here(
    schema: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match="not a strict schema"):
        ToolSpec("t", "", schema)
    with pytest.raises(ValueError, match="not a strict schema"):
        OutputSchema("o", schema)


def test_names_in_a_schema_are_not_taken_for_its_keywords() -> None:
    names = {"items": {"type": "string"}, "properties": {"type": "string"}}
    schema = {**SCHEMA, "properties": names, "required": ["items", "properties"]}
    assert ToolSpec("t", "", schema).schema == schema


@pytest.mark.parametrize("name", ["", "a b", "é", "a" * 65, "a\n"])
def test_a_name_openai_would_refuse_is_refused_here(name: str) -> None:
    with pytest.raises(ValueError, match="not a name"):
        ToolSpec(name, "", SCHEMA)
    with pytest.raises(ValueError, match="not a name"):
        OutputSchema(name, SCHEMA)
