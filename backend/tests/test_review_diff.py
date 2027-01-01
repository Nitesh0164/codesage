"""The patch of one file: understood exactly, or rejected without a word of it."""

import difflib
import random
from typing import Any

import pytest

from app.review import diff
from app.review.diff import (
    MAX_LINE_NUMBER,
    MAX_PATCH_CHARS,
    ChangedFile,
    FileStatus,
    LineKind,
    Rejected,
    RejectReason,
    is_safe_path,
    parse_file,
)

MARKER = "CONTENT-MARKER-51d0"
PATCH = (
    "@@ -1,3 +1,4 @@ def head():\n"
    " one\n"
    "-two\n"
    "+TWO\n"
    "+two and a half\n"
    " three\n"
    "@@ -10,2 +11,1 @@\n"
    " ten\n"
    "-eleven"
)


def _parse(patch: object = PATCH, **changes: Any) -> ChangedFile | Rejected:
    values = {"path": "app/x.py", "status": "modified", "patch": patch, **changes}
    return parse_file(**values)


def _parsed(patch: object = PATCH, **changes: Any) -> ChangedFile:
    result = _parse(patch, **changes)
    assert isinstance(result, ChangedFile), result
    return result


def _reason(patch: object = PATCH, **changes: Any) -> RejectReason:
    result = _parse(patch, **changes)
    assert isinstance(result, Rejected), result
    return result.reason


# --- Understood ---------------------------------------------------------------------


def test_every_line_has_its_numbers_in_both_versions() -> None:
    file = _parsed(additions=2, deletions=2)

    assert (file.path, file.previous_path) == ("app/x.py", None)
    assert file.status is FileStatus.MODIFIED
    first, second = file.hunks
    assert [
        (line.kind.value, line.old_number, line.new_number, line.text)
        for line in first.lines
    ] == [
        (" ", 1, 1, "one"),
        ("-", 2, None, "two"),
        ("+", None, 2, "TWO"),
        ("+", None, 3, "two and a half"),
        (" ", 3, 4, "three"),
    ]
    assert (second.old_start, second.old_count) == (10, 2)
    assert (second.new_start, second.new_count) == (11, 1)
    assert file.added_lines == {2, 3}
    assert file.commentable_lines == {1, 2, 3, 4, 11}


def test_a_new_and_a_removed_file() -> None:
    new = _parsed("@@ -0,0 +1,2 @@\n+a\n+b", status="added")
    assert new.added_lines == new.commentable_lines == {1, 2}
    assert (new.hunks[0].old_start, new.hunks[0].old_count) == (1, 0)

    gone = _parsed("@@ -1,2 +0,0 @@\n-a\n-b", status="removed")
    assert gone.added_lines == gone.commentable_lines == frozenset()


def test_a_hunk_that_only_removes_sits_before_the_next_line() -> None:
    [hunk] = _parsed("@@ -3,1 +2,0 @@\n-c").hunks
    assert (hunk.new_start, hunk.new_count) == (3, 0)


def test_a_rename_with_and_without_a_change() -> None:
    renamed = {"status": "renamed", "previous_path": "app/old.py"}

    assert _parsed(**renamed).previous_path == "app/old.py"
    same = _parsed(None, additions=0, deletions=0, **renamed)
    assert (same.previous_path, same.hunks) == ("app/old.py", ())
    # Only for a rename: GitHub sends it for nothing else.
    assert _parsed(previous_path="app/old.py").previous_path is None


def test_a_missing_line_break_at_the_end_is_no_line() -> None:
    marker = "\\ No newline at end of file"
    file = _parsed(f"@@ -1,1 +1,1 @@\n-a\n{marker}\n+b\n{marker}")
    assert [line.text for line in file.hunks[0].lines] == ["a", "b"]


def test_windows_line_ends_and_empty_lines_stay_as_they_are() -> None:
    file = _parsed("@@ -1,3 +1,4 @@\n a\r\n \r\n+\r\n\n")
    assert [line.text for line in file.hunks[0].lines] == ["a\r", "\r", "\r", ""]


@pytest.mark.parametrize("odd", ["\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u202e"])
def test_only_a_line_feed_ends_a_line(odd: str) -> None:
    file = _parsed(f"@@ -1,1 +1,2 @@\n+a{odd}+b\n c")
    assert [line.text for line in file.hunks[0].lines] == [f"a{odd}+b", "c"]
    assert file.added_lines == {1}


def test_lines_that_look_like_headers_are_lines_inside_a_hunk() -> None:
    lines = ["--- a/other.py", "+++ b/other.py", "+@@ -1,1 +1,1 @@", "+diff --git a b"]
    file = _parsed("@@ -1,1 +1,3 @@\n" + "\n".join(lines))
    assert [line.text for line in file.hunks[0].lines] == [line[1:] for line in lines]


def test_it_reads_what_difflib_writes() -> None:
    """Against an independent source of patches, and the files themselves."""
    random_ = random.Random(52)  # noqa: S311
    for _ in range(200):
        old = [random_.choice("abcdef") for _ in range(random_.randrange(1, 40))]
        new = list(old)
        for _ in range(random_.randrange(1, 6)):
            at = random_.randrange(len(new) + 1)
            new[at : at + random_.randrange(3)] = random_.choices("xyz", k=2)
        text = list(difflib.unified_diff(old, new, lineterm="", n=3))[2:]
        file = _parsed("\n".join(text))
        for hunk in file.hunks:
            for line in hunk.lines:
                if line.new_number is not None:
                    assert new[line.new_number - 1] == line.text
                if line.old_number is not None:
                    assert old[line.old_number - 1] == line.text


# --- Rejected -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "patch",
    [
        "no patch at all",
        " a line before any hunk",
        "@@ -1,1 +1,1 @@",
        "@@ nonsense @@\n a",
        # Shorter, and longer, than it says.
        "@@ -1,3 +1,3 @@\n a\n b",
        "@@ -1,1 +1,1 @@\n a\n b",
        "@@ -1,1 +1,1 @@\n a\n+b",
        "@@ -1,2 +1,1 @@\n+a\n+b",
        # Something else between or after the hunks.
        "@@ -1,1 +1,1 @@\n a\nwords",
        "@@ -1,1 +1,1 @@\n a\n\n",
        "@@ -1,1 +1,1 @@\n a\n--- a/other.py\n+++ b/other.py\n@@ -1,1 +1,1 @@\n b",
        "@@ -1,1 +1,1 @@\n a\n--- a/other.py",
        "diff --git a/x b/x\n@@ -1,1 +1,1 @@\n a",
        # Hunks that overlap, go backwards, or do not fit together.
        "@@ -1,2 +1,2 @@\n a\n b\n@@ -2,1 +2,1 @@\n b",
        "@@ -9,1 +9,1 @@\n a\n@@ -1,1 +1,1 @@\n b",
        "@@ -1,1 +1,1 @@\n a\n@@ -9,1 +8,1 @@\n b",
        "@@ -1,1 +5,1 @@\n a",
        "@@ -0,1 +0,1 @@\n a",
        "@@ -5,0 +5,0 @@\n a",
        "@@ -5,0 +5,0 @@",
        "@@ -5,0 +5,0 @@\n\\ No newline at end of file",
        # Numbers nobody can mean. Python refuses to read the last one at all.
        f"@@ -{MAX_LINE_NUMBER},1 +{MAX_LINE_NUMBER},1 @@\n a",
        f"@@ -{'9' * 5_000},1 +1,1 @@\n a",
        # A note about a line that is not there, or that is no note.
        "@@ -1,1 +1,1 @@\n\\ No newline at end of file\n a",
        "@@ -1,1 +1,1 @@\n-a\n\\secret\n+b",
        # Half a character.
        "@@ -1,1 +1,1 @@\n \ud800",
        7,
        b"@@ -1,1 +1,1 @@\n a",
    ],
    ids=lambda patch: repr(patch)[:40],
)
def test_a_patch_that_is_not_exactly_right_is_rejected(patch: object) -> None:
    assert _reason(patch) is RejectReason.MALFORMED


@pytest.mark.parametrize("patch", [None, ""])
@pytest.mark.parametrize("counts", [{}, {"additions": 0, "deletions": 1}])
def test_a_missing_patch_is_said_to_be_missing(
    patch: str | None, counts: dict[str, int]
) -> None:
    assert _reason(patch, **counts) is RejectReason.NO_PATCH


@pytest.mark.parametrize(
    "counts", [{"additions": 3}, {"deletions": 1}, {"additions": 2, "deletions": 0}]
)
def test_a_patch_with_a_part_missing_is_rejected(counts: dict[str, int]) -> None:
    assert _reason(**counts) is RejectReason.MALFORMED


@pytest.mark.parametrize("status", ["added", "removed"])
def test_a_patch_has_to_fit_to_the_status(status: str) -> None:
    assert _reason(status=status) is RejectReason.MALFORMED


def test_a_patch_that_is_too_large_is_not_read() -> None:
    head = "@@ -0,0 +1,1 @@\n+"
    fits = head + "x" * (MAX_PATCH_CHARS - len(head))
    assert _parsed(fits, status="added").added_lines == {1}
    assert _reason(fits + "x", status="added") is RejectReason.TOO_LARGE


@pytest.mark.parametrize("status", ["", "new", None, 1])
def test_an_unknown_status(status: object) -> None:
    assert _reason(status=status) is RejectReason.UNKNOWN_STATUS


BAD_PATHS = [
    "",
    "/etc/passwd",
    "../x.py",
    "a/../../x.py",
    "./x.py",
    "a//x.py",
    "a/",
    "a\\x.py",
    "C:/x.py",
    "c:x.py",
    ".git/hooks/x.py",
    "a/.GIT/x.py",
    "a\nb.py",
    "a\x00.py",
    "a\x7f.py",
    "a\u202eyp.exe",
    "a\u200b.py",
    "a\u2028.py",
    "\ud800.py",
    "key.pem ",
    " a/x.py",
    "a" * 1_025,
    None,
    7,
    ["x.py"],
]


@pytest.mark.parametrize("path", BAD_PATHS, ids=ascii)
def test_a_path_that_is_a_trick(path: object) -> None:
    assert not is_safe_path(path)
    result = _parse(path=path)
    # Not even the path is repeated.
    assert result == Rejected(None, RejectReason.BAD_PATH)
    renamed = _parse(status="renamed", previous_path=path)
    assert renamed == Rejected("app/x.py", RejectReason.BAD_PATH)


@pytest.mark.parametrize(
    "path", ["x.py", "a/b/c.py", "a b/ü.py", "..a/b..py", ".github/x.py", "a" * 1_024]
)
def test_an_ordinary_path(path: str) -> None:
    assert is_safe_path(path)


# --- Nothing of it comes out, whatever it is ------------------------------------------


def test_any_damage_is_rejected_or_understood_but_never_raises() -> None:
    random_ = random.Random(520)  # noqa: S311
    source = PATCH.replace("two", MARKER)
    pieces = ["@@", "\n", "+", "-", "\\", " ", "\r", "0", "9" * 30, "--- a", "\x00"]
    results = set()
    for _ in range(3_000):
        text = source
        for _ in range(random_.randrange(1, 4)):
            at = random_.randrange(len(text))
            text = (
                text[:at] + random_.choice(pieces) + text[at + random_.randrange(9) :]
            )
        result = _parse(text)
        results.add(type(result))
        assert MARKER not in repr(result)
    assert results == {ChangedFile, Rejected}


def test_an_error_of_the_library_does_not_come_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(lines: list[str]) -> None:
        raise RuntimeError(MARKER)

    monkeypatch.setattr(diff, "PatchSet", fail)
    assert _reason() is RejectReason.MALFORMED


def test_the_kinds_are_the_signs_of_a_patch() -> None:
    assert [kind.value for kind in LineKind] == ["+", "-", " "]
