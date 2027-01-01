"""The upper bound for the tokens of an input (``app.llm.tokens``)."""

import socket

import pytest

from app.llm.tokens import MESSAGE_OVERHEAD, SAFETY_MARGIN, max_input_tokens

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
