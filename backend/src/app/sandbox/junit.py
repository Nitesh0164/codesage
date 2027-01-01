"""Reads the report of pytest (JUnit XML). It comes out of the sandbox, so it may have
been written by the code under test: see ``app.sandbox``.

A document type is refused as soon as it begins. Without one there are no entities, and
so none of the tricks with them (one that holds a billion others, one that stands for a
file). The rest is bounded: how long, how deep, how many, how much text of each.

With ``expat`` directly: it calls us for each part, and nothing is kept but what is
taken here.
"""

import re
from dataclasses import dataclass, field, replace
from enum import StrEnum
from xml.parsers import expat

MAX_BYTES = 256_000
MAX_DEPTH = 8
MAX_ELEMENTS = 2_000
MAX_CASES = 200
MAX_NAME = 200
MAX_MESSAGE = 1_000
MAX_TEXT = 8_000


class Outcome(StrEnum):
    PASSED = "passed"
    # The test ran, and something in it was not as expected.
    FAILED = "failed"
    # Before or after the test: a fixture, an import.
    ERROR = "error"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class CaseResult:
    # Of the function, without the values of a parametrized test.
    name: str
    outcome: Outcome
    message: str = field(default="", repr=False)
    text: str = field(default="", repr=False)


_OUTCOMES = {
    "failure": Outcome.FAILED,
    "error": Outcome.ERROR,
    "skipped": Outcome.SKIPPED,
}
_PATHS = (
    ("testsuites", "testsuite", "testcase"),
    ("testsuite", "testcase"),
)


class _RefusedError(Exception):
    """Without a reason: it would quote the report."""


def read_report(content: bytes) -> tuple[CaseResult, ...] | None:
    """None: that is no report. Nothing of it may be believed then."""
    if not 0 < len(content) <= MAX_BYTES:
        return None
    reader = _Reader()
    try:
        # With a fixed encoding. The report could name another one, in which the same
        # bytes mean something else.
        content.decode("utf-8")
        return reader.read(content)
    except (UnicodeDecodeError, expat.ExpatError, _RefusedError):
        return None


class _Reader:
    def __init__(self) -> None:
        self._path: list[str] = []
        self._elements = 0
        self._cases: list[CaseResult] = []
        self._text: list[str] | None = None
        self._room = 0

    def read(self, content: bytes) -> tuple[CaseResult, ...]:
        parser = expat.ParserCreate("utf-8")
        parser.StartDoctypeDeclHandler = self._refuse
        parser.EntityDeclHandler = self._refuse
        parser.ProcessingInstructionHandler = self._refuse
        parser.StartElementHandler = self._start
        parser.EndElementHandler = self._end
        parser.CharacterDataHandler = self._characters
        parser.Parse(content, True)
        return tuple(self._cases)

    def _refuse(self, *_: object) -> None:
        raise _RefusedError

    def _start(self, name: str, attributes: dict[str, str]) -> None:
        self._elements += 1
        self._path.append(name)
        if self._elements > MAX_ELEMENTS or len(self._path) > MAX_DEPTH:
            raise _RefusedError
        if tuple(self._path) in _PATHS:
            test = re.sub(r"\[.*", "", attributes.get("name", ""), flags=re.DOTALL)
            if not test or len(test) > MAX_NAME or len(self._cases) == MAX_CASES:
                raise _RefusedError
            self._cases.append(CaseResult(test, Outcome.PASSED))
        elif (
            tuple(self._path[:-1]) in _PATHS
            and name in _OUTCOMES
            # Of two (a test that fails and then also cannot clean up) the first one.
            and self._cases[-1].outcome is Outcome.PASSED
        ):
            self._cases[-1] = replace(
                self._cases[-1],
                outcome=_OUTCOMES[name],
                message=attributes.get("message", "")[:MAX_MESSAGE],
            )
            self._text, self._room = [], MAX_TEXT

    def _characters(self, text: str) -> None:
        if self._text is not None and self._room > 0:
            self._text.append(text[: self._room])
            self._room -= len(text)

    def _end(self, _: str) -> None:
        self._path.pop()
        if self._text is not None and tuple(self._path) in _PATHS:
            self._cases[-1] = replace(self._cases[-1], text="".join(self._text))
            self._text = None
