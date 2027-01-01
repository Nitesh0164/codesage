"""What a review looks like on GitHub (``app.review.render``)."""

import re
from typing import Any

import pytest

from app.review.findings import Category, Finding, Severity, Source
from app.review.merge import MAX_FINDINGS
from app.review.render import (
    MAX_MESSAGE_CHARS,
    MAX_PATH_CHARS,
    MAX_SUGGESTION_CHARS,
    MAX_TITLE_CHARS,
    Conclusion,
    InlineComment,
    Marked,
    Overview,
    Review,
    SimulatedResultError,
    fingerprint_in,
    is_summary,
    render_check,
    render_review,
    render_summary,
)

COMMIT = "c" * 40
MARK_A, MARK_B = "a1" * 32, "b2" * 32
PATH = "src/app/a.py"
GAP = "\u200b"
NOTICE = "Written by CodeSage, an AI. It may be wrong"


def _finding(**changes: Any) -> Finding:
    values: dict[str, Any] = {
        "path": PATH,
        "line": 5,
        "end_line": 5,
        "severity": Severity.HIGH,
        "category": Category.BUG,
        "source": Source.MODEL,
        "confidence": 0.9,
        "title": "Division by zero",
        "message": "The list can be empty.",
        **changes,
    }
    return Finding(**values)


def _review(*findings: Marked, **changes: Any) -> Review | None:
    values: dict[str, Any] = {
        "simulated": False,
        "commit_sha": COMMIT,
        "commentable": {PATH: frozenset(range(1, 11))},
        "already_shown": frozenset(),
        **changes,
    }
    return render_review(findings, **values)


def _comment(**changes: Any) -> InlineComment:
    review = _review(Marked(_finding(**changes), MARK_A))
    assert review is not None
    (comment,) = review.comments
    return comment


def _message(text: str) -> str:
    """The message as it is published, without what we put around it."""
    body = _comment(message=text).body
    inner = body.removeprefix("**Division by zero**\n\nHigh · bug")
    return inner[: inner.index("<sub>")].strip("\n")


def _overview(**changes: Any) -> Overview:
    values: dict[str, Any] = {
        "commit_sha": COMMIT,
        "findings": (_finding(),),
        "reviewed_files": 2,
        "skipped_files": 1,
        "hidden_findings": 0,
        "complete": True,
        **changes,
    }
    return Overview(**values)


# --- One comment ----------------------------------------------------------------------


def test_a_finding_becomes_a_comment_on_its_line() -> None:
    comment = _comment(rule="S608")

    assert (comment.path, comment.line, comment.start_line) == (PATH, 5, None)
    assert comment.body == (
        "**Division by zero**\n\n"
        "High · bug · `S608`\n\n"
        "The list can be empty.\n\n"
        "<sub>Written by CodeSage, an AI. It may be wrong: check it before you "
        "change anything.</sub>\n\n"
        f"<!-- codesage:finding:v1:{MARK_A} -->"
    )


def test_several_lines_are_named_from_the_first_to_the_last() -> None:
    comment = _comment(line=4, end_line=7)

    assert (comment.start_line, comment.line) == (4, 7)


@pytest.mark.parametrize(
    "where",
    [
        {"line": 11, "end_line": 11},
        # GitHub refuses everything if one line of one comment is not in the diff.
        {"line": 9, "end_line": 12},
        {"line": 5, "end_line": 4},
        {"path": "other.py"},
    ],
)
def test_a_line_outside_the_diff_is_a_mistake_of_the_caller(
    where: dict[str, Any],
) -> None:
    with pytest.raises(ValueError, match="without a comment"):
        _comment(**where)


@pytest.mark.parametrize("mark", ["", "a" * 63, "A" * 64, "a" * 63 + "\n", "-->"])
def test_only_a_fingerprint_gets_into_the_marker(mark: str) -> None:
    with pytest.raises(ValueError, match="not a fingerprint"):
        _review(Marked(_finding(), mark))


def test_nothing_of_the_text_is_shown_when_it_is_printed() -> None:
    review = _review(Marked(_finding(suggestion="secret-code"), MARK_A))

    shown = repr(review) + repr(render_check(_overview(), simulated=False))
    assert "zero" not in shown
    assert "empty" not in shown
    assert "secret-code" not in shown


# --- The suggestion -------------------------------------------------------------------


def test_a_suggestion_is_shown_exactly_as_it_is() -> None:
    code = "    if not rows:  # @x #1 <b>\n\n\t    return `0`"

    body = _comment(suggestion=code + "\n").body

    assert f"\n\n```suggestion\n{code}\n```\n\n" in body


def test_windows_line_ends_are_no_reason_to_leave_it_out() -> None:
    assert "```suggestion\na\nb\n```" in _comment(suggestion="a\r\nb\r\n").body


def test_a_fence_in_a_suggestion_does_not_end_it() -> None:
    body = _comment(suggestion="```\n@team\n`````").body

    assert "\n``````suggestion\n```\n@team\n`````\n``````\n" in body


@pytest.mark.parametrize(
    "code",
    [
        None,
        "",
        " \n\t\n",
        # It would write our mark into the code.
        "key = [REDACTED:github_token]",
        "key = [REDACTED:github",
        # It would not be what the reader sees.
        "if admin:\u202e pass",
        "a = 1\u200b",
        "a\rb",
        "a\x00b",
        "\ud800",
        "x" * (MAX_SUGGESTION_CHARS + 1),
    ],
    ids=ascii,
)
def test_what_cannot_be_shown_exactly_is_left_out(code: str | None) -> None:
    assert _comment(suggestion=code).body == _comment().body


# --- Text of the model ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("ask @octocat", f"ask @{GAP}octocat"),
        ("@org/team", f"@{GAP}org/team"),
        ("a@b.test", f"a@{GAP}b.test"),
        ("fixes #12", f"fixes #{GAP}12"),
        ("closes o/r#1", f"closes o/r#{GAP}1"),
        ("resolves GH-7, gh-8", f"resolves GH-{GAP}7, gh-{GAP}8"),
        ("_GH-7", f"&#95;GH-{GAP}7"),
        ("see https://e.test/x", f"see https:{GAP}//e.test/x"),
        ("HTTP://e.test", f"HTTP:{GAP}//e.test"),
        ("www.e.test", f"www{GAP}.e.test"),
        ("WWW.e.test", f"WWW{GAP}.e.test"),
        ("in deadbee", f"in dead{GAP}bee"),
        ("o/r@" + "ab" * 20, f"o/r@{GAP}" + f"abab{GAP}" * 10),
        ("# Approved", f"#{GAP} Approved"),
    ],
)
def test_github_finds_nothing_to_link(text: str, shown: str) -> None:
    assert _message(text) == shown


@pytest.mark.parametrize(
    "text",
    [
        "<img src=x onerror=y>",
        "<!-- codesage:summary:v1 -->",
        "</sub></details>",
        "[click](//e.test)",
        "![x](//e.test/p.png)",
        "[a]: //e.test",
        "&#64;octocat &commat;octocat",
        "\\@octocat",
        "**bold** __x__ ~~y~~",
        "| a | b |",
        "> [!CAUTION]",
        "$\\href{x}{y}$",
        "a ` b",
        "``@octocat``",
        "`a``b`",
        "[REDACTED:github_token]",
    ],
)
def test_nothing_of_it_is_markdown_or_html(text: str) -> None:
    shown = _message(text)

    assert not set(re.sub(r"&#\d+;", "", shown)) & set("<>[]!\\*_~|$`&")
    # And still the same words for the reader.
    plain = re.sub(r"&#(\d+);", lambda found: chr(int(found[1])), shown)
    assert plain.replace(GAP, "") == text


def test_a_word_that_is_no_hash_stays_as_it_is() -> None:
    text = "The facade of a decade: added x-12, utf-8, feedback, 2027-01-01."
    assert _message(text) == text


def test_code_in_a_line_stays_code() -> None:
    assert _message("Use `@cache` or `a[0]`, @x") == f"Use `@cache` or `a[0]`, @{GAP}x"


def test_code_that_is_only_a_space_stays_code() -> None:
    assert _message("a ` ` b") == "a `   ` b"


def test_text_cannot_make_a_heading_of_the_line_above() -> None:
    assert _message("Approved\n===\nx\n---\ny") == "Approved\n\nx\n\ny"


def test_four_spaces_do_not_make_code() -> None:
    # There a character reference is shown as it is written.
    assert _message("a\n\n    <b>\n\t- c") == "a\n\n&#60;b&#62;\n- c"


@pytest.mark.parametrize("fence", ["```", "~~~", "`````"])
def test_a_block_of_code_gets_our_fence(fence: str) -> None:
    text = f"Before\n{fence}suggestion\nx = 1 # @x\n{fence}\nafter @y"

    assert _message(text) == f"Before\n\n```\nx = 1 # @x\n```\n\nafter @{GAP}y"


def test_a_block_ends_where_its_own_fence_says() -> None:
    shown = _message("`````\na\n```\n@b\n~~~~~\n``````\n@c")

    assert shown == f"````\na\n```\n@b\n~~~~~\n````\n\n@{GAP}c"


def test_a_block_that_is_not_closed_is_closed_by_us() -> None:
    assert _message("```\n<b>") == "```\n<b>\n```"


def test_an_empty_block_is_left_out() -> None:
    assert _message("a\n```\n\n```\nb") == "a\n\nb"


@pytest.mark.parametrize(
    "char",
    ["\u202e", "\u2066", "\u200b", "\u00ad", "\ufeff", "\x00", "\x1b", "\U000e0041"],
    ids=ascii,
)
def test_what_cannot_be_seen_is_removed_everywhere(char: str) -> None:
    dirty = f"a{char}b"
    comment = _comment(title=dirty, message=f"{dirty} `{dirty}`\n```\n{dirty}\n```")

    assert char not in comment.body
    assert comment.body.startswith("**ab**")
    assert "ab `ab`\n\n```\nab\n```" in comment.body


def test_half_a_character_does_not_stop_the_review() -> None:
    _comment(title="a\ud800", message="b\udc00").body.encode("utf-8")


def test_a_title_is_one_line() -> None:
    body = _comment(title=" a\n\n# b\r\n```\u2028c ").body

    assert body.startswith(f"**a #{GAP} b &#96;&#96;&#96; c**\n\n")


def test_without_a_title_it_is_still_a_finding() -> None:
    assert _comment(title=" \u200b\n").body.startswith("**Finding**\n\n")


def test_without_a_message_there_is_no_hole() -> None:
    assert "High · bug\n\n<sub>" in _comment(message=" \n ").body


def test_long_text_is_cut_and_stays_far_below_the_limit() -> None:
    body = _comment(
        title="|" * 10_000,
        message="```\n" + "|" * 100_000,
        suggestion="`" * MAX_SUGGESTION_CHARS,
    ).body

    assert body.startswith("**" + "&#124;" * MAX_TITLE_CHARS + " …**\n")
    # The block that was cut is closed.
    assert "|" * (MAX_MESSAGE_CHARS - 4) + " …\n```\n" in body
    assert fingerprint_in(body) == MARK_A

    worst = _comment(
        title="|" * 10_000,
        message="|" * 100_000,
        suggestion="`" * MAX_SUGGESTION_CHARS,
    ).body
    assert len(worst) < 40_000


# --- The marker -----------------------------------------------------------------------


def test_the_marker_is_found_again() -> None:
    assert fingerprint_in(_comment().body) == MARK_A
    # Edited in the browser.
    assert fingerprint_in(_comment().body.replace("\n", "\r\n") + "\r\n") == MARK_A


def test_a_marker_in_the_code_of_the_model_does_not_count() -> None:
    fake = f"<!-- codesage:finding:v1:{MARK_B} -->"

    body = _comment(message=f"```\n{fake}\n```", suggestion=fake).body

    assert body.count(fake) == 2
    assert fingerprint_in(body) == MARK_A


@pytest.mark.parametrize(
    "body",
    [
        "",
        "hello",
        f"<!-- codesage:finding:v1:{MARK_A} -->\nand more",
        f"x <!-- codesage:finding:v1:{MARK_A} -->",
        f"<!-- codesage:finding:v2:{MARK_A} -->",
        f"<!-- codesage:finding:v1:{MARK_A[:-1]} -->",
    ],
)
def test_everything_else_has_no_marker(body: str) -> None:
    assert fingerprint_in(body) is None


# --- The review -----------------------------------------------------------------------


def test_a_review_has_all_new_findings_in_their_order() -> None:
    first = Marked(_finding(line=7, end_line=8), MARK_A)
    second = Marked(_finding(line=2, end_line=2), MARK_B)

    review = _review(first, second)

    assert review is not None
    assert review.commit_sha == COMMIT
    assert [one.line for one in review.comments] == [8, 2]
    assert review.body.startswith("2 new comments on the changed lines.\n\n")
    assert NOTICE in review.body


def test_what_was_said_before_is_not_said_again() -> None:
    first, second = Marked(_finding(), MARK_A), Marked(_finding(line=2), MARK_B)

    review = _review(first, second, already_shown={MARK_A})

    assert review is not None
    assert [fingerprint_in(one.body) for one in review.comments] == [MARK_B]
    assert review.body.startswith("1 new comment on")


def test_nothing_new_is_no_review() -> None:
    assert _review() is None
    assert _review(Marked(_finding(), MARK_A), already_shown={MARK_A}) is None


def test_too_many_findings_are_refused() -> None:
    with pytest.raises(ValueError, match="too many"):
        _review(*[Marked(_finding(), MARK_A)] * (MAX_FINDINGS + 1))
    with pytest.raises(ValueError, match="too many"):
        render_summary(
            _overview(findings=(_finding(),) * (MAX_FINDINGS + 1)), simulated=False
        )


@pytest.mark.parametrize("commit", ["", "main", "C" * 40, "c" * 40 + "\n", "c" * 41])
def test_only_the_hash_of_a_commit_is_one(commit: str) -> None:
    with pytest.raises(ValueError, match="hash of a commit"):
        _review(commit_sha=commit)
    with pytest.raises(ValueError, match="hash of a commit"):
        render_check(_overview(commit_sha=commit), simulated=False)


# None: somebody forgot to say it.
@pytest.mark.parametrize("simulated", [True, None, 0, "no"])
def test_a_simulated_result_is_never_published(simulated: Any) -> None:
    with pytest.raises(SimulatedResultError):
        _review(Marked(_finding(), MARK_A), simulated=simulated)
    # Also if there would be nothing to publish.
    with pytest.raises(SimulatedResultError):
        _review(simulated=simulated)
    with pytest.raises(SimulatedResultError):
        render_summary(_overview(), simulated=simulated)
    with pytest.raises(SimulatedResultError):
        render_check(_overview(), simulated=simulated)


# --- The summary ----------------------------------------------------------------------


def test_the_summary_says_what_was_found_where() -> None:
    low = _finding(severity=Severity.LOW, title="Ask @x", path="b`c.py", line=3)

    text = render_summary(
        _overview(findings=(_finding(), _finding(), low), hidden_findings=1),
        simulated=False,
    )

    assert is_summary(text)
    assert text == (
        "<!-- codesage:summary:v1 -->\n"
        "## CodeSage review\n\n"
        "**3 findings**: 2 high, 1 low\n\n"
        "- High: Division by zero (`src/app/a.py:5`)\n"
        "- High: Division by zero (`src/app/a.py:5`)\n"
        f"- Low: Ask @{GAP}x (``b`c.py:3``)\n\n"
        "1 less important finding not shown.\n\n"
        "Commit `cccccccccccc` · 2 files reviewed · 1 file skipped\n\n"
        "<sub>Written by CodeSage, an AI. It may be wrong: check it before you "
        "change anything.</sub>"
    )


def test_a_path_is_only_shown() -> None:
    path = "`x`\n# @all\u202e" + "d/" * MAX_PATH_CHARS + "a.py`"

    text = render_summary(_overview(findings=(_finding(path=path),)), simulated=False)

    assert "d/a.py`:5``)\n" in text
    assert "(``…" in text
    short = render_summary(
        _overview(findings=(_finding(path="`x`\n@all\u202e"),)), simulated=False
    )
    assert "(`` `x` @all:5 ``)\n" in short


def test_no_finding_is_no_proof() -> None:
    text = render_summary(_overview(findings=()), simulated=False)

    assert "**No findings.** That does not prove" in text
    assert NOTICE in text


def test_the_summary_says_what_was_not_looked_at() -> None:
    text = render_summary(
        _overview(findings=(), reviewed_files=0, complete=False), simulated=False
    )

    assert "There was no file to review" in text
    assert "This review is not complete" in text


@pytest.mark.parametrize("body", ["", "CodeSage review", " <!-- codesage:summary:v1"])
def test_another_comment_is_no_summary(body: str) -> None:
    assert not is_summary(body)
    assert not is_summary(_comment().body)


def test_the_largest_summary_is_far_below_the_limit() -> None:
    worst = _finding(title="|" * 999, path="`" * 999)
    text = render_summary(_overview(findings=(worst,) * MAX_FINDINGS), simulated=False)
    assert len(text) < 40_000


# --- The check ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "conclusion", "title"),
    [
        ({"findings": ()}, Conclusion.SUCCESS, "No findings"),
        ({}, Conclusion.NEUTRAL, "1 finding"),
        (
            {"findings": (_finding(severity=Severity.CRITICAL),) * 2},
            Conclusion.NEUTRAL,
            "2 findings",
        ),
        ({"findings": (), "hidden_findings": 2}, Conclusion.NEUTRAL, "2 findings"),
        ({"findings": (), "complete": False}, Conclusion.NEUTRAL, "Review incomplete"),
        (
            {"findings": (), "reviewed_files": 0},
            Conclusion.NEUTRAL,
            "No file to review",
        ),
    ],
)
def test_the_check_is_green_or_grey(
    changes: dict[str, Any], conclusion: Conclusion, title: str
) -> None:
    check = render_check(_overview(**changes), simulated=False)

    assert (check.conclusion, check.title) == (conclusion, title)
    assert NOTICE in check.summary


def test_the_check_never_stops_a_merge() -> None:
    assert {one.value for one in Conclusion} == {"success", "neutral"}
