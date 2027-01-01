"""The patch of one file of a pull request, as GitHub returns it.

"List pull request files" gives each file a ``patch``: the hunks alone, without
the ``---`` and ``+++`` lines. It is missing for binary files and for changes
that are too large.

Everything in it was written by a stranger. So nothing is repaired or guessed:
a patch that is not exactly right is ``Rejected``, with a reason and never with
its text. No function here raises because of what is in a patch.

unidiff reads the hunks. It is lenient where we are not: lines it does not
understand are kept as "info", and the numbers of one hunk are not compared with
those of the next. Those checks are added here. They matter because the line
numbers decide where a comment appears on GitHub.
"""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cached_property

from unidiff.patch import PatchedFile, PatchSet

MAX_PATCH_CHARS = 1_000_000
MAX_PATH_CHARS = 1_024
# No file has more lines. Keeps nonsense out of every later calculation.
MAX_LINE_NUMBER = 10_000_000

# What a line of a patch can start with. Everything else is refused before unidiff
# sees it: then it can find neither a second file nor a header in there.
_LINE_STARTS = frozenset("@+- \\")
_DRIVE = re.compile(r"[A-Za-z]:")
# Control characters, invisible ones (also those that turn the direction of the
# text around), halves of characters, and other kinds of line breaks.
_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


class FileStatus(StrEnum):
    ADDED = "added"
    MODIFIED = "modified"
    REMOVED = "removed"
    RENAMED = "renamed"
    COPIED = "copied"
    CHANGED = "changed"
    UNCHANGED = "unchanged"


_HAS_OLD_NAME = frozenset({FileStatus.RENAMED, FileStatus.COPIED})


class RejectReason(StrEnum):
    # Not the name of a file inside a repository.
    BAD_PATH = "bad_path"
    # The name of a file with secrets, or one with a key in it.
    HIDDEN_PATH = "hidden_path"
    UNKNOWN_STATUS = "unknown_status"
    # GitHub shows no patch: binary, or too large for it.
    NO_PATCH = "no_patch"
    TOO_LARGE = "too_large"
    # Not a patch, or one that contradicts itself or GitHub's own numbers.
    MALFORMED = "malformed"
    # The text of the file is not the one the patch leads to.
    OTHER_VERSION = "other_version"


@dataclass(frozen=True)
class Rejected:
    """``path`` is None if the path itself is the problem."""

    path: str | None
    reason: RejectReason


class LineKind(StrEnum):
    ADDED = "+"
    REMOVED = "-"
    CONTEXT = " "


@dataclass(frozen=True)
class DiffLine:
    kind: LineKind
    # None: the line is not in that version of the file.
    old_number: int | None
    new_number: int | None
    text: str = field(repr=False)


@dataclass(frozen=True)
class Hunk:
    """``*_start`` is the first line it covers. If it covers none, the line it
    would be: git writes the one before, which makes every sum a special case."""

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: tuple[DiffLine, ...] = field(repr=False)


@dataclass(frozen=True)
class ChangedFile:
    path: str
    previous_path: str | None
    status: FileStatus
    hunks: tuple[Hunk, ...]

    @cached_property
    def added_lines(self) -> frozenset[int]:
        """Numbers in the new version."""
        return self._new_numbers(LineKind.ADDED)

    @cached_property
    def commentable_lines(self) -> frozenset[int]:
        """Where GitHub accepts a comment on the new side: every line that is in
        a hunk, changed or not."""
        return self._new_numbers(LineKind.ADDED, LineKind.CONTEXT)

    def _new_numbers(self, *kinds: LineKind) -> frozenset[int]:
        return frozenset(
            line.new_number
            for hunk in self.hunks
            for line in hunk.lines
            if line.new_number is not None and line.kind in kinds
        )


def is_safe_path(path: object) -> bool:
    """A file inside the repository, written in the one usual way.

    Stricter than git: what is only ever used to confuse is refused. A name
    with a space at its end, for example, is not recognised as what it is.
    """
    if not isinstance(path, str) or not 0 < len(path) <= MAX_PATH_CHARS:
        return False
    if "\\" in path or _DRIVE.match(path):
        return False
    if any(unicodedata.category(char) in _BAD_CATEGORIES for char in path):
        return False
    return all(
        part not in ("", ".", "..") and part == part.strip() and part.lower() != ".git"
        for part in path.split("/")
    )


def parse_file(
    *,
    path: object,
    status: object,
    patch: object,
    previous_path: object = None,
    additions: int | None = None,
    deletions: int | None = None,
) -> ChangedFile | Rejected:
    """One entry of GitHub's list. ``additions`` and ``deletions`` are GitHub's
    own counts; if the patch does not have as many, a part of it is missing."""
    if not is_safe_path(path):
        return Rejected(None, RejectReason.BAD_PATH)
    name = str(path)
    try:
        kind = FileStatus(str(status))
    except ValueError:
        return Rejected(name, RejectReason.UNKNOWN_STATUS)
    old_name: str | None = None
    if kind in _HAS_OLD_NAME:
        if not is_safe_path(previous_path):
            return Rejected(name, RejectReason.BAD_PATH)
        old_name = str(previous_path)

    if patch is None or patch == "":
        if additions == 0 and deletions == 0:
            # Only renamed, or an empty file.
            return ChangedFile(name, old_name, kind, ())
        return Rejected(name, RejectReason.NO_PATCH)
    if not isinstance(patch, str):
        return Rejected(name, RejectReason.MALFORMED)
    if len(patch) > MAX_PATCH_CHARS:
        return Rejected(name, RejectReason.TOO_LARGE)
    hunks = _hunks(patch)
    if hunks is None or not _agrees(hunks, kind, additions, deletions):
        return Rejected(name, RejectReason.MALFORMED)
    return ChangedFile(name, old_name, kind, hunks)


def _hunks(patch: str) -> tuple[Hunk, ...] | None:
    # Only \n ends a line. `splitlines` knows many more characters, and then every
    # number after one of them would be wrong.
    lines = patch.split("\n")
    if lines[-1] == "":
        lines.pop()
    if not all(line == "" or line[0] in _LINE_STARTS for line in lines):
        return None
    try:
        # Half a character cannot be sent anywhere.
        patch.encode("utf-8")
        files = PatchSet(
            ["--- a/file\n", "+++ b/file\n", *(f"{line}\n" for line in lines)]
        )
        if len(files) != 1:
            return None
        return _checked(files[0], lines)
    except Exception:
        # Whatever it was, its message may quote the patch.
        return None


def _checked(parsed: PatchedFile, lines: list[str]) -> tuple[Hunk, ...] | None:
    # Every line is in a hunk or is the header of one. What unidiff did not
    # understand, or put somewhere else, is missing in this sum.
    if len(parsed) + sum(len(hunk) for hunk in parsed) != len(lines):
        return None
    hunks: list[Hunk] = []
    # The first line after the previous hunk, in both versions.
    old_next = new_next = 1
    for raw in parsed:
        if raw.source_length == 0 and raw.target_length == 0:
            return None
        old_start = raw.source_start + (raw.source_length == 0)
        new_start = raw.target_start + (raw.target_length == 0)
        # Between two hunks nothing has changed, so the distance is the same in
        # both versions. Also: they come in order and do not overlap.
        if old_start - old_next != new_start - new_next or old_start < old_next:
            return None
        old_next = old_start + raw.source_length
        new_next = new_start + raw.target_length
        if max(old_next, new_next) > MAX_LINE_NUMBER:
            return None
        content: list[DiffLine] = []
        for line in raw:
            if line.line_type == "\\":
                # "\ No newline at end of file": about the line before it.
                if not content or not line.value.startswith(" "):
                    return None
                continue
            content.append(
                DiffLine(
                    kind=LineKind(line.line_type),
                    old_number=line.source_line_no,
                    new_number=line.target_line_no,
                    text=line.value.removesuffix("\n"),
                )
            )
        hunks.append(
            Hunk(
                old_start=old_start,
                old_count=raw.source_length,
                new_start=new_start,
                new_count=raw.target_length,
                lines=tuple(content),
            )
        )
    return tuple(hunks)


def _agrees(
    hunks: tuple[Hunk, ...],
    status: FileStatus,
    additions: int | None,
    deletions: int | None,
) -> bool:
    """Does the patch fit to what else GitHub says about the file?"""
    if status is FileStatus.ADDED and any(hunk.old_count for hunk in hunks):
        return False
    if status is FileStatus.REMOVED and any(hunk.new_count for hunk in hunks):
        return False
    return additions in (None, _count(hunks, LineKind.ADDED)) and deletions in (
        None,
        _count(hunks, LineKind.REMOVED),
    )


def _count(hunks: Iterable[Hunk], kind: LineKind) -> int:
    return sum(line.kind is kind for hunk in hunks for line in hunk.lines)
