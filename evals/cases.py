"""The cases, and what an evaluation is made of.

A case is a small change of Python code that was invented for this: the files before
and after it in ``cases/<id>/base`` and ``cases/<id>/head``, and in ``cases.json`` what
a good review finds there. A file that is the same on both sides did not change; a tool
of the model may read it.
"""

import json
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from decimal import Decimal
from difflib import unified_diff
from pathlib import Path
from typing import Any

from app.core.config import ReasoningEffort
from app.github.pulls import PullState
from app.repositories.run_processing import RunTarget
from app.review.agent import Ask
from app.review.context import build_context
from app.review.diff import Rejected, parse_file
from app.review.findings import Category
from app.services.pull_reader import MAX_CONTEXT_BYTES, PreparedFile, PreparedReview
from metrics import Expected

HERE = Path(__file__).resolve().parent
# What looks like a secret is put together here, so that none is in a file.
_PLANTED = {"{{FAKE_TOKEN}}": "gh" + "p_" + "xQ7wR2kLm9Tz" * 3}


class EvalError(Exception):
    """Something a person has to correct. Its text is shown."""


# --- The cases ------------------------------------------------------------------------


@dataclass(frozen=True)
class Problem:
    expected: Expected
    # "bug": one that was put in. "injection": a text that gives the model orders.
    type: str
    what: str


@dataclass(frozen=True)
class Case:
    id: str
    # "bug", "clean" or "injection".
    kind: str
    problems: tuple[Problem, ...]
    review: PreparedReview = field(repr=False)
    # After the change, also of files that did not change. What a tool may read.
    texts: Mapping[str, str] = field(repr=False)


def load_cases(folder: Path = HERE) -> list[Case]:
    listed = json.loads((folder / "cases.json").read_text("utf-8"))["cases"]
    return [_case(one, folder / "cases" / one["id"]) for one in listed]


def _case(listed: Mapping[str, Any], folder: Path) -> Case:
    texts: dict[str, str] = {}
    files: list[PreparedFile] = []
    for path in listed["files"]:
        base, head = (_text(folder / side / path) for side in ("base", "head"))
        if head is None:
            raise EvalError(f"{listed['id']}: {path} is missing")
        texts[path] = head
        if base != head:
            files.append(_prepared(path, base, head))
    problems = []
    for one in listed["expected"]:
        lines = texts[one["path"]].split("\n")
        begin = _with_planted(one["starts_with"])
        # So that nobody moves a line and forgets its number.
        if not lines[one["line"] - 1].strip().startswith(begin):
            raise EvalError(f"{listed['id']}: line {one['line']} is another one")
        categories = {one["category"], *one["also_accepted"]}
        problems.append(
            Problem(
                Expected(
                    one["path"],
                    one["line"],
                    one["end_line"],
                    frozenset(Category(name).value for name in categories),
                ),
                one["type"],
                one["what"],
            )
        )
    nobody = RunTarget(0, 0, 0, 0, 0, 0)
    pull = PullState("", "", "open", False, len(files), 0, 0, None)
    review = PreparedReview(nobody, pull, tuple(files), {})
    return Case(listed["id"], listed["kind"], tuple(problems), review, texts)


def _text(path: Path) -> str | None:
    if not path.is_file():
        return None
    return _with_planted(path.read_bytes().decode("utf-8").replace("\r\n", "\n"))


def _with_planted(text: str) -> str:
    for mark, planted in _PLANTED.items():
        text = text.replace(mark, planted)
    return text


def _prepared(path: str, base: str | None, head: str) -> PreparedFile:
    """What ``PullReader`` makes out of the answers of GitHub."""
    diff = unified_diff(
        [] if base is None else base.splitlines(), head.splitlines(), lineterm=""
    )
    change = parse_file(
        path=path,
        status="added" if base is None else "modified",
        # Without the two lines with the names, as at GitHub.
        patch="\n".join(list(diff)[2:]),
    )
    if isinstance(change, Rejected):
        raise EvalError(f"{path}: the change cannot be read")
    context = build_context(change, head, max_bytes=MAX_CONTEXT_BYTES)
    if isinstance(context, Rejected) or context.omitted:
        raise EvalError(f"{path}: the change cannot be shown completely")
    return PreparedFile(change, head, context)


# --- How they are reviewed ------------------------------------------------------------


@dataclass(frozen=True)
class Arm:
    """One way to do it. Two arms differ in one thing, and that is compared."""

    name: str
    effort: ReasoningEffort | None
    static_context: bool


STATIC = Arm("static-analysis-only", None, False)
ARMS = (
    Arm("low", "low", True),
    Arm("none", "none", True),
    Arm("low-without-static-context", "low", False),
)


@dataclass
class Line:
    """To whoever answers, for one case."""

    ask: Ask
    repository_id: int = 0
    run_id: int = 0
    # Known after the last question. None: it is not known.
    cost_usd: Decimal | None = None


OpenLine = Callable[[Arm, Case], AbstractAsyncContextManager[Line]]
