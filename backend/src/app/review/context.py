"""The lines of a changed file that are sent to the model: as few as possible.

Each hunk with at most ``MAX_WINDOW`` lines around it, and nothing else of the
file. Every line has its number in the new version, because that is what a comment
needs; removed lines have none.

**Secrets are removed from the whole file first, then it is cut.** The other way
round, the middle of a private key would be left without its BEGIN and END, and
nobody would know what it is. The old version is rebuilt and treated the same way:
removed lines are sent too, and a key may begin in a line that is still there.

**If it does not fit, whole hunks are left out** and named in the result. A hunk
is never cut: half a change looks like a mistake.
"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from app.review.diff import (
    ChangedFile,
    Hunk,
    LineKind,
    Rejected,
    RejectReason,
)
from app.review.filters import Skip, why_skipped
from app.review.redaction import MARK, redact

# CLAUDE.md, "Privacy rules".
MAX_WINDOW = 60
# The two versions of one line lost different parts. Then all of it goes.
_MIXED = "[REDACTED:mixed]"
# Other files are only not worth a review. These may not be shown at all.
_MAY_NOT_BE_SHOWN = {
    Skip.BAD_PATH: RejectReason.BAD_PATH,
    Skip.SENSITIVE_FILE: RejectReason.HIDDEN_PATH,
    Skip.KEY_IN_PATH: RejectReason.HIDDEN_PATH,
}
# The longest line of `_header`, for numbers of up to eight digits.
_HEADER_BYTES = 30


@dataclass(frozen=True)
class LineRange:
    """Lines of the new version, both ends included. ``last`` is ``first - 1`` for
    a hunk that only removes: it sits before ``first``."""

    first: int
    last: int


@dataclass(frozen=True)
class FileContext:
    path: str
    # Empty if nothing fits.
    text: str = field(repr=False)
    hunks: tuple[LineRange, ...]
    omitted: tuple[LineRange, ...]
    # GitHub accepts a comment there, and the model has seen the line.
    commentable_lines: frozenset[int]
    # Marks in ``text``, by type.
    redactions: Mapping[str, int]


@dataclass(frozen=True)
class CleanRow:
    kind: LineKind
    number: int | None
    text: str

    def __repr__(self) -> str:
        return f"CleanRow(number={self.number})"


def build_context(
    file: ChangedFile,
    new_text: str,
    *,
    max_bytes: int,
    window: int = MAX_WINDOW,
) -> FileContext | Rejected:
    """``new_text``: the whole file after the change.

    ``Rejected`` if it is not the version the patch leads to. Then every line
    number would be wrong. Also for a file that may not be shown: whoever calls
    this should have left it out before, but must not be able to forget it.
    """
    if type(window) is not int or not 0 <= window <= MAX_WINDOW:
        raise ValueError(f"the window has to be between 0 and {MAX_WINDOW} lines")
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("max_bytes has to be a number above zero")
    skip = why_skipped(file.path, previous_path=file.previous_path)
    if skip in _MAY_NOT_BE_SHOWN:
        return Rejected(None, _MAY_NOT_BE_SHOWN[skip])
    new_lines = lines_of(new_text)
    if not _fits(file, new_lines):
        return Rejected(file.path, RejectReason.OTHER_VERSION)
    rows, places = clean_rows(file, new_lines)
    sizes = [0]
    for row in rows:
        sizes.append(sizes[-1] + len(_shown(row).encode("utf-8")))

    chosen: list[tuple[int, int]] = []
    sent: list[Hunk] = []
    omitted: list[Hunk] = []
    used = 0
    for index, hunk in enumerate(file.hunks):
        begin, end = places[index]
        # The window ends where the next hunk begins. If that one is sent as well,
        # the two are joined; if it is left out, nothing of it is shown.
        before = places[index - 1][1] if index else 0
        after = places[index + 1][0] if index + 1 < len(places) else len(rows)
        first, last = max(begin - window, before), min(end + window, after)
        joined = bool(chosen) and first <= chosen[-1][1]
        start = max(first, chosen[-1][1]) if joined else first
        cost = sizes[last] - sizes[start]
        if not joined:
            cost += _HEADER_BYTES
        if used + cost > max_bytes:
            omitted.append(hunk)
            continue
        used += cost
        sent.append(hunk)
        if joined:
            chosen[-1] = (chosen[-1][0], last)
        else:
            chosen.append((first, last))

    text = "".join(
        _header(rows[first:last]) + "".join(_shown(row) for row in rows[first:last])
        for first, last in chosen
    )
    return FileContext(
        path=file.path,
        text=text,
        hunks=tuple(_range(hunk) for hunk in sent),
        omitted=tuple(_range(hunk) for hunk in omitted),
        commentable_lines=frozenset(
            line.new_number
            for hunk in sent
            for line in hunk.lines
            if line.new_number is not None
        ),
        redactions=MappingProxyType(dict(sorted(Counter(MARK.findall(text)).items()))),
    )


def lines_of(text: str) -> list[str]:
    lines = text.split("\n")
    # The last line ends with \n as well. After it there is no other one.
    if lines[-1] == "":
        lines.pop()
    return lines


def _range(hunk: Hunk) -> LineRange:
    return LineRange(hunk.new_start, hunk.new_start + hunk.new_count - 1)


def _fits(file: ChangedFile, new_lines: list[str]) -> bool:
    for hunk in file.hunks:
        if hunk.new_start - 1 + hunk.new_count > len(new_lines):
            return False
        for line in hunk.lines:
            if line.new_number is not None and (
                line.text.rstrip("\r") != new_lines[line.new_number - 1].rstrip("\r")
            ):
                return False
    return True


def clean_rows(
    file: ChangedFile, new_lines: list[str]
) -> tuple[list[CleanRow], list[tuple[int, int]]]:
    """Every line of both versions in the order of a diff, without secrets, and
    where in it each hunk is."""
    # (kind, number in the old version, number in the new version)
    order: list[tuple[LineKind, int | None, int | None]] = []
    old_lines: list[str] = []
    places: list[tuple[int, int]] = []
    new_next = 1

    def unchanged(until: int) -> None:
        for number in range(new_next, until):
            old_lines.append(new_lines[number - 1])
            order.append((LineKind.CONTEXT, len(old_lines), number))

    for hunk in file.hunks:
        unchanged(hunk.new_start)
        begin = len(order)
        for line in hunk.lines:
            if line.old_number is not None:
                old_lines.append(line.text)
            order.append((line.kind, line.old_number, line.new_number))
        places.append((begin, len(order)))
        new_next = hunk.new_start + hunk.new_count
    unchanged(len(new_lines) + 1)

    # The marks keep the lines, so the numbers still fit.
    clean_new = redact("\n".join(new_lines)).text.split("\n")
    clean_old = redact("\n".join(old_lines)).text.split("\n")
    rows = []
    for kind, old, new in order:
        if new is None and old is not None:
            text = clean_old[old - 1]
        elif old is None and new is not None:
            text = clean_new[new - 1]
        else:
            assert old is not None and new is not None  # noqa: S101
            text = _cleanest(new_lines[new - 1], clean_new[new - 1], clean_old[old - 1])
        rows.append(CleanRow(kind, new, text))
    return rows, places


def _cleanest(original: str, new: str, old: str) -> str:
    """A line that is in both versions. What was found in one of them is a secret
    in the other one too."""
    if new == old or old == original:
        return new
    if new == original:
        return old
    return _MIXED


def _shown(row: CleanRow) -> str:
    number = "" if row.number is None else str(row.number)
    text = row.text.rstrip("\r")
    return f"{number:>6} {row.kind.value} {text}\n"


def _header(rows: list[CleanRow]) -> str:
    numbers = [row.number for row in rows if row.number is not None]
    if not numbers:
        return "@@ removed lines @@\n"
    return f"@@ lines {numbers[0]}-{numbers[-1]} @@\n"
