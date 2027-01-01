"""What a review looks like on GitHub: the comments, the summary, the check.

The text comes from a model that has read the code of a stranger. It is shown to
people who trust what stands under the name of CodeSage, and GitHub acts on parts
of it. So **nothing of it is Markdown unless it was written here**:

- Prose is made of plain characters. What starts something in Markdown or HTML is
  written as a character reference (``&#91;``), so there are no links, no images, no
  tags and no headings.
- GitHub looks for @names, #numbers, addresses and hashes of commits in the finished
  page, where a character reference is a normal character again. That is why there a
  character without a width is put in between.
- Code stays code, between fences made here that are longer than any row of
  backticks inside. The word behind a fence is dropped: ``suggestion`` is one that
  GitHub acts on.
- Characters that cannot be seen or that turn the direction around are removed.

A suggestion is the only text that one click turns into code. It is shown exactly as
it is or not at all.

A simulated result is refused. It is never published, and that must not depend on
whoever calls this.
"""

import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from app.review.findings import Finding, Severity
from app.review.merge import MAX_FINDINGS

# GitHub takes 65,536 characters for a comment and 65,535 for a part of a check.
# Cut off is what the model wrote, before it is escaped (up to eight characters for
# one), so that no fence and no marker is ever cut in two.
MAX_TITLE_CHARS = 200
MAX_MESSAGE_CHARS = 3_000
MAX_SUGGESTION_CHARS = 4_000
MAX_PATH_CHARS = 300

_NOTICE = (
    "<sub>Written by CodeSage, an AI. It may be wrong: check it before you change "
    "anything.</sub>"
)
_SUMMARY_MARK = "<!-- codesage:summary:v1 -->"
_FINDING_MARK = re.compile(r"<!-- codesage:finding:v1:([0-9a-f]{64}) -->")
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class SimulatedResultError(Exception):
    """Somebody wanted to publish what no model has said."""

    def __init__(self) -> None:
        super().__init__("A simulated review is never published.")


class Conclusion(StrEnum):
    """Of the check. There is no ``failure`` and no ``action_required``: CodeSage may
    be wrong, and so it never stops a merge."""

    SUCCESS = "success"
    NEUTRAL = "neutral"


@dataclass(frozen=True)
class Marked:
    """A finding with its ``merge.fingerprint``, by which it is known again."""

    finding: Finding
    fingerprint: str


@dataclass(frozen=True)
class InlineComment:
    """``line`` is the last one. ``start_line`` is only there if there are several."""

    path: str
    line: int
    start_line: int | None
    body: str = field(repr=False)


@dataclass(frozen=True)
class Review:
    commit_sha: str
    body: str = field(repr=False)
    comments: tuple[InlineComment, ...]


@dataclass(frozen=True)
class Overview:
    """What the summary and the check are made of."""

    commit_sha: str
    # All that were found, also those that an earlier review has already shown.
    findings: tuple[Finding, ...]
    reviewed_files: int
    # Too large, generated, or of a kind that is never sent.
    skipped_files: int
    # Left out because there were too many of them.
    hidden_findings: int
    # False: a limit was reached before the whole change was looked at.
    complete: bool


@dataclass(frozen=True)
class CheckResult:
    conclusion: Conclusion
    title: str
    summary: str = field(repr=False)


# --- What is published ----------------------------------------------------------------


def render_review(
    findings: Sequence[Marked],
    *,
    simulated: bool,
    commit_sha: str,
    commentable: Mapping[str, frozenset[int]],
    already_shown: Collection[str],
) -> Review | None:
    """``commentable``: by path, the lines GitHub accepts a comment on.
    ``already_shown``: the fingerprints of our earlier comments on this pull
    request. ``None`` if nothing is left to say: a review without a comment would
    only send a mail to everybody."""
    _require_real(simulated)
    _require_sha(commit_sha)
    if len(findings) > MAX_FINDINGS:
        raise ValueError("too many findings for one review")
    comments = [
        _inline_comment(one, commentable.get(one.finding.path, frozenset()))
        for one in findings
        if one.fingerprint not in already_shown
    ]
    if not comments:
        return None
    return Review(
        commit_sha=commit_sha,
        body=f"{_count(len(comments), 'new comment')} on the changed lines.\n\n"
        f"{_NOTICE}",
        comments=tuple(comments),
    )


def render_summary(overview: Overview, *, simulated: bool) -> str:
    """The one comment of a pull request that is written again after every push."""
    _require_real(simulated)
    return f"{_SUMMARY_MARK}\n## CodeSage review\n\n{_overview(overview)}"


def render_check(overview: Overview, *, simulated: bool) -> CheckResult:
    _require_real(simulated)
    found = len(overview.findings) + overview.hidden_findings
    if found:
        title = _count(found, "finding")
    elif not overview.reviewed_files:
        title = "No file to review"
    elif not overview.complete:
        title = "Review incomplete"
    else:
        title = "No findings"
    # Green only if all of it was looked at and nothing was found.
    good = not found and overview.complete and overview.reviewed_files > 0
    return CheckResult(
        conclusion=Conclusion.SUCCESS if good else Conclusion.NEUTRAL,
        title=title,
        summary=_overview(overview),
    )


def is_summary(body: str) -> bool:
    """Only the text. Who wrote it has to be asked as well."""
    return body.startswith(_SUMMARY_MARK)


def fingerprint_in(body: str) -> str | None:
    """Of one of our comments on a line. Only the last line counts: above it stands
    text of the model, which could quote a marker in its code."""
    found = _FINDING_MARK.fullmatch(body.rstrip().rpartition("\n")[2])
    return None if found is None else found[1]


def _inline_comment(marked: Marked, commentable: frozenset[int]) -> InlineComment:
    finding = marked.finding
    mark = f"<!-- codesage:finding:v1:{marked.fingerprint} -->"
    if not _FINDING_MARK.fullmatch(mark):
        raise ValueError("not a fingerprint")
    whole = range(finding.line, finding.end_line + 1)
    if not whole or not commentable.issuperset(whole):
        # GitHub would refuse the whole review because of it. ``merge`` sees to it.
        raise ValueError("a finding is on a line without a comment")
    parts = [
        f"**{_line(finding.title)}**",
        _labels(finding),
        _text(finding.message),
        _suggestion(finding.suggestion),
        _NOTICE,
        mark,
    ]
    return InlineComment(
        path=finding.path,
        line=finding.end_line,
        start_line=None if len(whole) == 1 else finding.line,
        body="\n\n".join(part for part in parts if part),
    )


def _labels(finding: Finding) -> str:
    labels = [finding.severity.value.capitalize(), finding.category.value]
    if finding.rule is not None:
        labels.append(_code(finding.rule))
    return " · ".join(labels)


def _suggestion(text: str | None) -> str:
    """Empty if there is none, or if it could not be shown exactly."""
    if text is None:
        return ""
    code = text.replace("\r\n", "\n").removesuffix("\n")
    if (
        not code.strip()
        or len(code) > MAX_SUGGESTION_CHARS
        or "[REDACTED:" in code
        or _visible(code) != code
    ):
        return ""
    return _fenced(code, "suggestion")


def _overview(overview: Overview) -> str:
    _require_sha(overview.commit_sha)
    if len(overview.findings) > MAX_FINDINGS:
        raise ValueError("too many findings for one summary")
    parts = []
    if overview.findings:
        count = Counter(finding.severity for finding in overview.findings)
        parts.append(
            f"**{_count(len(overview.findings), 'finding')}**: "
            + ", ".join(f"{count[one]} {one.value}" for one in Severity if count[one])
        )
        parts.append("\n".join(_entry(finding) for finding in overview.findings))
    elif overview.reviewed_files:
        parts.append("**No findings.** That does not prove that there are no mistakes.")
    else:
        parts.append("**There was no file to review.**")
    if overview.hidden_findings:
        less = _count(overview.hidden_findings, "less important finding")
        parts.append(f"{less} not shown.")
    if not overview.complete:
        parts.append(
            "**This review is not complete**: a limit was reached before all of the "
            "change was looked at."
        )
    parts.append(
        f"Commit {_code(overview.commit_sha[:12])} · "
        f"{_count(overview.reviewed_files, 'file')} reviewed · "
        f"{_count(overview.skipped_files, 'file')} skipped"
    )
    parts.append(_NOTICE)
    return "\n\n".join(parts)


def _entry(finding: Finding) -> str:
    path = finding.path
    if len(path) > MAX_PATH_CHARS:
        # The name of the file is at the end.
        path = "…" + path[-MAX_PATH_CHARS:]
    severity = finding.severity.value.capitalize()
    return f"- {severity}: {_line(finding.title)} ({_code(f'{path}:{finding.line}')})"


def _count(number: int, what: str) -> str:
    return f"{number} {what}" if number == 1 else f"{number} {what}s"


def _require_real(simulated: bool) -> None:
    # Not `if simulated`: a None from somewhere says nothing, and is refused too.
    if simulated is not False:
        raise SimulatedResultError


def _require_sha(commit_sha: str) -> None:
    if not _SHA.fullmatch(commit_sha):
        raise ValueError("not the hash of a commit")


# --- Text of somebody else ------------------------------------------------------------

# A character without a width. GitHub's search for names ends there.
_GAP = "\u200b"
_ACTIVE = re.compile(r"[&<>\[\]!\\*_~|$`]")
_LINKED = re.compile(
    r"""
      (?<=[@\#])         # @name, #12, owner/repo#12, a mail address
    | (?<=:)(?=//)       # https://
    | (?<=www)(?=\.)     # www.
    | (?<=gh-)(?=\d)     # GH-12
    """,
    re.IGNORECASE | re.VERBOSE,
)
# The hash of a commit, also a short one.
_HASH = re.compile(r"(?<![0-9a-z])[0-9a-f]{7,64}(?![0-9a-z])", re.IGNORECASE)
# One backtick on each side and none next to them: no doubt about where it ends.
_SPAN = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
_FENCE = re.compile(r"\s*(`{3,}|~{3,})")
# Below a line of text it would make a heading of it.
_RULE = re.compile(r"[-=\s]+")
_INVISIBLE = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})


def _visible(text: str) -> str:
    """Without what cannot be seen: control characters, those that turn the direction
    of reading around, and half characters, which could not even be sent."""
    return "".join(
        char
        for char in text
        if char in "\n\t" or unicodedata.category(char) not in _INVISIBLE
    )


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + " …"


def _line(text: str) -> str:
    """One line of prose, for a title."""
    words = " ".join(_visible(_spaced(text)).split())
    return _prose(_cut(words, MAX_TITLE_CHARS)) or "Finding"


def _text(text: str) -> str:
    """Prose and blocks of code. A block that is not closed ends with the text."""
    out: list[str] = []
    code: list[str] | None = None
    fence = ""
    for line in _cut(_visible(_newlines(text)).strip(), MAX_MESSAGE_CHARS).split("\n"):
        if code is not None:
            if set(line.strip()) == {fence[0]} and len(line.strip()) >= len(fence):
                out.append(_block(code))
                code = None
            else:
                code.append(line)
        elif opened := _FENCE.match(line):
            fence, code = opened[1], []
        elif _RULE.fullmatch(line) or not line:
            out.append("")
        else:
            # Without the spaces in front: four of them would make code of it, and
            # there a character reference is shown as it is written.
            out.append(_prose(line.strip()))
    if code is not None:
        out.append(_block(code))
    return "\n".join(out).strip("\n")


def _block(code: list[str]) -> str:
    # With an empty line around it, whatever stands there.
    text = "\n".join(code)
    return f"\n{_fenced(text)}\n" if text.strip() else ""


def _spaced(text: str) -> str:
    return re.sub(r"[\r\n\t\u2028\u2029]+", " ", text)


def _newlines(text: str) -> str:
    return re.sub(r"\r\n?|[\u2028\u2029]", "\n", text)


def _prose(line: str) -> str:
    """Code between single backticks stays. Everything else becomes plain text."""
    out = []
    end = 0
    for span in _SPAN.finditer(line):
        out += [_plain(line[end : span.start()]), _code(span[1])]
        end = span.end()
    return "".join([*out, _plain(line[end:])])


def _plain(text: str) -> str:
    text = _LINKED.sub(_GAP, text)
    # After every fourth character: what is left is too short to be one.
    text = _HASH.sub(lambda found: re.sub("(.{4})", rf"\1{_GAP}", found[0]), text)
    return _ACTIVE.sub(lambda found: f"&#{ord(found[0])};", text)


def _code(text: str) -> str:
    """Code inside a line. Nothing in it is read as Markdown or as a name."""
    text = _visible(_spaced(text))
    fence = "`" * (_longest_row(text) + 1)
    # GitHub takes one space away on each side, if there is one on both.
    space = " " if text[:1] in ("`", " ") or text[-1:] in ("`", " ") else ""
    return f"{fence}{space}{text}{space}{fence}"


def _fenced(code: str, word: str = "") -> str:
    fence = "`" * max(3, _longest_row(code) + 1)
    return f"{fence}{word}\n{code}\n{fence}"


def _longest_row(text: str) -> int:
    return max((len(row) for row in re.findall("`+", text)), default=0)
