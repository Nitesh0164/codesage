"""The lines that are sent: few, numbered, without secrets, within the budget."""

import dataclasses
import difflib
import random
import string
from typing import Any

import pytest

from app.review.context import (
    MAX_WINDOW,
    CleanRow,
    FileContext,
    LineRange,
    build_context,
)
from app.review.diff import ChangedFile, LineKind, Rejected, RejectReason, parse_file

PLENTY = 1_000_000
TOKEN = "ghp" + "_" + "aB3dE6gH9j" * 4
KEY_BEGIN = "-----BEGIN " + "PRIVATE KEY-----"
KEY_END = "-----END " + "PRIVATE KEY-----"
KEY_BODY = [(f"aB{number}" + "xY7/Q" * 13)[:64] for number in range(10, 30)]


def _change(old: list[str], new: list[str], n: int = 3) -> ChangedFile:
    patch = "\n".join(list(difflib.unified_diff(old, new, lineterm="", n=n))[2:])
    file = parse_file(path="app/x.py", status="modified", patch=patch)
    assert isinstance(file, ChangedFile), file
    return file


def _context(
    old: list[str], new: list[str], *, n: int = 3, **changes: Any
) -> FileContext:
    values = {"max_bytes": PLENTY, **changes}
    result = build_context(_change(old, new, n), "\n".join(new) + "\n", **values)
    assert isinstance(result, FileContext), result
    return result


def _numbered(count: int) -> list[str]:
    return [f"line {number}" for number in range(1, count + 1)]


def _sent_numbers(context: FileContext) -> list[int]:
    return [
        int(line[:6]) for line in context.text.split("\n") if line[:6].strip().isdigit()
    ]


def test_the_change_with_the_lines_around_it() -> None:
    old = _numbered(9)
    new = [*old[:4], "new five", *old[5:]]

    context = _context(old, new, n=1, window=2)

    assert context.text == (
        "@@ lines 2-8 @@\n"
        "     2   line 2\n"
        "     3   line 3\n"
        "     4   line 4\n"
        "       - line 5\n"
        "     5 + new five\n"
        "     6   line 6\n"
        "     7   line 7\n"
        "     8   line 8\n"
    )
    assert context.path == "app/x.py"
    assert context.hunks == (LineRange(4, 6),)
    assert context.omitted == ()
    # Only what GitHub accepts, not everything that was sent.
    assert context.commentable_lines == {4, 5, 6}
    assert context.redactions == {}


def test_never_more_than_sixty_lines_around() -> None:
    old = _numbered(500)
    new = [*old[:249], "x", *old[250:]]

    context = _context(old, new, n=0)

    assert _sent_numbers(context) == list(range(250 - MAX_WINDOW, 251 + MAX_WINDOW))


@pytest.mark.parametrize("window", [-1, 61, True, 1.0])
def test_the_window_cannot_be_larger(window: Any) -> None:
    with pytest.raises(ValueError, match="window"):
        _context(["a"], ["b"], window=window)


@pytest.mark.parametrize("max_bytes", [0, -1, True])
def test_the_budget_is_a_number_above_zero(max_bytes: Any) -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        _context(["a"], ["b"], max_bytes=max_bytes)


def test_windows_that_touch_are_joined_and_no_line_is_sent_twice() -> None:
    old = _numbered(100)
    new = list(old)
    for number in (10, 21, 80):
        new[number - 1] = "x"

    context = _context(old, new, n=0, window=5)

    assert context.text.count("@@ lines") == 2
    assert _sent_numbers(context) == [*range(5, 27), *range(75, 86)]
    assert context.hunks == (LineRange(10, 10), LineRange(21, 21), LineRange(80, 80))


def test_a_new_a_removed_and_an_empty_file() -> None:
    added = parse_file(path="a.py", status="added", patch="@@ -0,0 +1,1 @@\n+a")
    gone = parse_file(path="a.py", status="removed", patch="@@ -1,1 +0,0 @@\n-a")
    renamed = parse_file(
        path="a.py",
        status="renamed",
        previous_path="b.py",
        patch=None,
        additions=0,
        deletions=0,
    )
    texts = []
    for file, text in ((added, "a"), (gone, ""), (renamed, "a\n")):
        assert isinstance(file, ChangedFile)
        context = build_context(file, text, max_bytes=PLENTY)
        assert isinstance(context, FileContext)
        texts.append(context.text)
    assert texts == [
        "@@ lines 1-1 @@\n     1 + a\n",
        "@@ removed lines @@\n       - a\n",
        "",
    ]


def test_windows_line_ends_are_no_difference() -> None:
    file = _change(["a", "b"], ["a", "c"])
    context = build_context(file, "a\r\nc\r\n", max_bytes=PLENTY)
    assert isinstance(context, FileContext)
    assert "\r" not in context.text


@pytest.mark.parametrize("text", ["", "line 1\n", "other\n" * 9, "line 1\nx\nline 4\n"])
def test_another_version_of_the_file_is_rejected(text: str) -> None:
    old = _numbered(9)
    file = _change(old, [*old[:4], "x", *old[5:]])

    assert build_context(file, text, max_bytes=PLENTY) == Rejected(
        "app/x.py", RejectReason.OTHER_VERSION
    )


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("app/secrets.py", RejectReason.HIDDEN_PATH),
        (f"app/{TOKEN}/x.py", RejectReason.HIDDEN_PATH),
        ("../x.py", RejectReason.BAD_PATH),
    ],
)
def test_a_file_that_may_not_be_shown_is_rejected(
    path: str, reason: RejectReason
) -> None:
    file = _change(["a"], ["b"])
    for hidden in (
        dataclasses.replace(file, path=path),
        dataclasses.replace(file, previous_path=path),
    ):
        # Without the path: that is what may not be shown.
        assert build_context(hidden, "b", max_bytes=PLENTY) == Rejected(None, reason)


# --- The budget -----------------------------------------------------------------------


def _three_hunks() -> tuple[list[str], list[str]]:
    old = _numbered(300)
    new = list(old)
    new[9] = "first"
    new[289] = "third"
    new[149:150] = ["a large one " * 5] * 20
    return old, new


def test_a_hunk_that_does_not_fit_is_left_out_as_a_whole_and_named() -> None:
    old, new = _three_hunks()

    context = _context(old, new, n=0, window=2, max_bytes=400)

    assert context.hunks == (LineRange(10, 10), LineRange(309, 309))
    assert context.omitted == (LineRange(150, 169),)
    assert "a large one" not in context.text
    assert context.commentable_lines == {10, 309}


def test_nothing_of_an_omitted_hunk_is_in_the_window_of_another_one() -> None:
    old = _numbered(40)
    new = list(old)
    new[9] = "first"
    new[12:13] = ["a large one " * 5] * 20
    new[35] = "third"

    context = _context(old, new, n=0, window=30, max_bytes=900)

    assert context.omitted == (LineRange(13, 32),)
    assert "a large one" not in context.text
    assert "first" in context.text
    assert "third" in context.text


def test_exactly_the_budget_and_one_byte_less() -> None:
    old, new = ["a"], ["ü"]
    # The header is counted at its longest: 30 bytes.
    needed = 30 + len("       - a\n     1 + ü\n".encode())

    assert _context(old, new, max_bytes=needed).omitted == ()
    nothing = _context(old, new, max_bytes=needed - 1)
    assert (nothing.text, nothing.hunks) == ("", ())
    assert nothing.omitted == (LineRange(1, 1),)


def test_whatever_the_change_the_rules_hold() -> None:
    random_ = random.Random(53)  # noqa: S311
    for _ in range(300):
        old = [
            "".join(random_.choices("abü ", k=9))
            for _ in range(random_.randrange(1, 90))
        ]
        new = list(old)
        for _ in range(random_.randrange(1, 7)):
            at = random_.randrange(len(new) + 1)
            new[at : at + random_.randrange(4)] = random_.choices(
                ["x", "yy"], k=random_.randrange(4)
            )
        if new == old or not new:
            continue
        n, window = random_.randrange(4), random_.randrange(12)
        budget = random_.randrange(40, 1_500)
        file = _change(old, new, n)
        context = _context(old, new, n=n, window=window, max_bytes=budget)

        assert len(context.text.encode()) <= budget
        assert len(context.hunks) + len(context.omitted) == len(file.hunks)
        numbers = _sent_numbers(context)
        assert numbers == sorted(set(numbers))
        assert context.commentable_lines <= set(numbers) & file.commentable_lines
        for line in context.text.split("\n"):
            if line[:6].strip().isdigit():
                assert new[int(line[:6]) - 1] == line[9:]
        for left_out in context.omitted:
            assert not set(numbers) & set(range(left_out.first, left_out.last + 1))


# --- Secrets --------------------------------------------------------------------------


def _shows_no_key(context: FileContext) -> None:
    for line in KEY_BODY:
        assert line not in context.text


def test_secrets_are_gone_on_every_side() -> None:
    old = [f'a = "{TOKEN}"', f'b = "{TOKEN}"', "c = 1"]
    new = [f'a = "{TOKEN}"', f'b = "{TOKEN}x"', "c = 1"]

    context = _context(old, new)

    assert TOKEN[:12] not in context.text
    assert context.redactions == {"github_token": 3}
    assert TOKEN not in repr(context)


def test_a_key_block_cut_by_the_window_is_still_one() -> None:
    # The lines of this one are too short to be noticed alone.
    short = [line[:30] for line in KEY_BODY]
    new = ["x = 1", KEY_BEGIN, *short, KEY_END, "y = 2", "z = 3"]
    old = [*new[:-1], "z = 4"]

    context = _context(old, new, n=0, window=6)

    for line in short:
        assert line not in context.text
    assert KEY_END not in context.text
    assert "y = 2" in context.text


def test_a_key_whose_begin_was_removed_stays_hidden() -> None:
    """In the new version nothing says any more what these lines are."""
    short = [line[:30] for line in KEY_BODY[:3]]
    new = ["x = 1", *short, "y = 2"]
    old = ["x = 1", KEY_BEGIN, *short, "y = 2"]

    for before, after in ((old, new), (new, old)):
        context = _context(before, after)
        for line in short:
            assert line not in context.text
        assert "y = 2" in context.text


def test_a_removed_secret_is_hidden_too() -> None:
    context = _context([KEY_BEGIN, *KEY_BODY, KEY_END, "a"], ["a"])
    _shows_no_key(context)
    assert set(context.redactions) == {"private_key"}


def test_a_line_that_is_secret_for_two_reasons_is_hidden_completely() -> None:
    # Before, it is the value of a password and has a token in it. After, only the
    # token is left to be noticed.
    old = ["password = (", f'"{"hunter" + "2"}", x)  # {TOKEN}', "a"]
    new = ["b = (", f'"{"hunter" + "2"}", x)  # {TOKEN}', "a"]

    context = _context(old, new)

    assert "hunter" not in context.text
    assert TOKEN not in context.text
    assert context.redactions == {"mixed": 1}


def test_the_objects_show_no_text() -> None:
    assert repr(CleanRow(LineKind.ADDED, 7, "x = 1")) == "CleanRow(number=7)"
    marker = "CONTENT" + "".join(string.ascii_uppercase[:5])
    old, new = [marker], [marker + "x"]
    assert marker not in repr(_context(old, new))
    assert marker not in repr(_change(old, new))
