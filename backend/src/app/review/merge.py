"""One list out of what the model, ruff and bandit found.

What is shown has to be worth reading, and GitHub has to accept it:

1. Only lines that are in the diff. A tool reads the whole file, so for its findings
   the line has to be changed: old problems are not the matter of this pull request.
2. The same thing in the same place is said once. The text of the model wins, it knows
   the change. Of the tool, its rule stays; the severity and the confidence are the
   higher ones of the two: somebody else saw it as well.
3. Then only what is sure enough, the most important first, and not too many.

The order of the input changes nothing.
"""

import hashlib
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum

from app.review.findings import Finding, Severity

MIN_CONFIDENCE = 0.6
MAX_FINDINGS = 15
# A finding of the model about more lines than this is about the whole, and not the
# same as what a tool says about one line of it.
MAX_SAME_PLACE_LINES = 10

_RANK = {
    Severity.CRITICAL: 0,
    Severity.HIGH: 1,
    Severity.MEDIUM: 2,
    Severity.LOW: 3,
}


class Dropped(StrEnum):
    # Not a line that was changed or shown.
    NOT_IN_DIFF = "not_in_diff"
    DUPLICATE = "duplicate"
    LOW_CONFIDENCE = "low_confidence"
    TOO_MANY = "too_many"


@dataclass(frozen=True)
class Merged:
    kept: tuple[Finding, ...]
    dropped: Counter[Dropped]


def merge(
    model: Iterable[Finding],
    tools: Iterable[Finding],
    *,
    commentable: Mapping[str, frozenset[int]],
    changed: Mapping[str, frozenset[int]],
) -> Merged:
    """``commentable`` and ``changed``: by path, the lines of the new version that
    GitHub accepts a comment on, and those of them that were added."""
    dropped: Counter[Dropped] = Counter()
    from_model = _in_diff(model, commentable, commentable, dropped)
    from_tools = _in_diff(tools, changed, commentable, dropped)

    kept = _without_repeats(from_model, _same_words, dropped)
    alone = []
    for finding in _without_repeats(from_tools, _same_rule, dropped):
        index = _index_of_same(finding, kept)
        if index is None:
            alone.append(finding)
        else:
            kept[index] = _joined(kept[index], finding)
            dropped[Dropped.DUPLICATE] += 1
    kept += alone

    # Not `<`: a confidence that is no number (NaN) is not enough either.
    sure = [finding for finding in kept if finding.confidence >= MIN_CONFIDENCE]
    dropped[Dropped.LOW_CONFIDENCE] += len(kept) - len(sure)
    sure.sort(key=_order)
    dropped[Dropped.TOO_MANY] += len(sure[MAX_FINDINGS:])
    # Without the reasons that did not occur.
    return Merged(tuple(sure[:MAX_FINDINGS]), +dropped)


def _order(finding: Finding) -> tuple[object, ...]:
    return (
        _RANK[finding.severity],
        # No number (NaN) has no place in any order. Here it gets the last one.
        -finding.confidence if finding.confidence >= 0 else 1.0,
        finding.path,
        finding.line,
        # Only so that there is exactly one order.
        finding.end_line,
        finding.source,
        finding.rule or "",
        finding.category,
        finding.title,
        finding.message,
        finding.suggestion or "",
    )


def _in_diff(
    findings: Iterable[Finding],
    first_line: Mapping[str, frozenset[int]],
    all_lines: Mapping[str, frozenset[int]],
    dropped: Counter[Dropped],
) -> list[Finding]:
    result = []
    for finding in findings:
        if finding.line not in first_line.get(finding.path, frozenset()):
            dropped[Dropped.NOT_IN_DIFF] += 1
            continue
        # GitHub refuses a comment if one of its lines is not in the diff.
        lines = all_lines.get(finding.path, frozenset())
        end = finding.line
        while end < finding.end_line and end + 1 in lines:
            end += 1
        if end != finding.end_line:
            # What would replace all lines does not fit to fewer of them.
            finding = replace(finding, end_line=end, suggestion=None)
        result.append(finding)
    return sorted(result, key=_order)


def _without_repeats(
    findings: Iterable[Finding],
    matter: Callable[[Finding], str],
    dropped: Counter[Dropped],
) -> list[Finding]:
    """The best of those that overlap and are about the same matter."""
    kept: list[Finding] = []
    for finding in findings:
        if any(
            matter(finding) == matter(other) and _overlap(finding, other)
            for other in kept
        ):
            dropped[Dropped.DUPLICATE] += 1
        else:
            kept.append(finding)
    return kept


def _overlap(one: Finding, other: Finding) -> bool:
    return (
        one.path == other.path
        and one.line <= other.end_line
        and other.line <= one.end_line
    )


def _index_of_same(tool: Finding, findings: list[Finding]) -> int | None:
    """Which finding of the model says the same? Two texts cannot be compared for
    that, so: the same kind of problem, and the line is one of a few. Another rule
    that already found its text is another matter."""
    candidates = [
        (tool.line - finding.line, index)
        for index, finding in enumerate(findings)
        if finding.path == tool.path
        and finding.category == tool.category
        and finding.line <= tool.line <= finding.end_line
        and finding.end_line - finding.line < MAX_SAME_PLACE_LINES
        and finding.rule in (None, tool.rule)
    ]
    return min(candidates)[1] if candidates else None


def _joined(model: Finding, tool: Finding) -> Finding:
    return replace(
        model,
        severity=min(model.severity, tool.severity, key=_RANK.__getitem__),
        # In this order: max() keeps the first one if the other is no number.
        confidence=max(tool.confidence, model.confidence),
        rule=tool.rule,
    )


# --- The same matter ------------------------------------------------------------------


def _normal(text: str) -> str:
    """The words, without what changes from one answer of the model to the next."""
    plain = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(re.findall(r"\w+", plain))


def _same_words(finding: Finding) -> str:
    return _normal(finding.title)


def _same_rule(finding: Finding) -> str:
    return f"{finding.source}:{finding.rule}"


def fingerprint(finding: Finding, line_text: str) -> str:
    """The same for the same finding after the next push, to say it only once.

    Without the number of the line: lines above it may have come or gone. Two equal
    lines in one file with the same problem have the same one. The spaces do not
    count, so it also survives a block that moves to the right.
    """
    matter = finding.rule or _normal(finding.title)
    # JSON keeps the parts apart, whatever is in them.
    parts = json.dumps([finding.path, matter, " ".join(line_text.split())])
    return hashlib.sha256(parts.encode("ascii")).hexdigest()
