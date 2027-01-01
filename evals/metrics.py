"""What a run of the evaluation is worth, in numbers. Only arithmetic in here.

**When does a finding count?** It is in the right file, of a kind that fits, and it
begins at most ``NEAR`` lines away from the problem. This is a check of place and kind.
Nobody reads the text here: a wrong sentence at the right line counts as well. So a
good number still has to be looked at by a person.

- hit: an expected problem with its finding. One finding for one problem.
- exact: a hit that begins inside of the expected lines, and not only near them.
- repeat: one more finding about a problem that already has one. Neither right nor
  wrong, so it is counted on its own.
- false positive: everything else that was reported. In a clean change that is all.

The numbers are small. So each share keeps its counts and has an interval.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass

# A comment a few lines above the mistake still helps whoever reads it.
NEAR = 3
# 95 percent, both sides.
_Z = 1.959964


@dataclass(frozen=True)
class Expected:
    path: str
    line: int
    end_line: int
    # The kinds that fit. Some mistakes can be called a bug or a security hole.
    categories: frozenset[str]


@dataclass(frozen=True)
class Reported:
    path: str
    line: int
    category: str


@dataclass(frozen=True)
class CaseScore:
    """Positions in the two lists that were compared."""

    # Expected problem -> the finding that reports it.
    hits: dict[int, int]
    exact: frozenset[int]
    missed: tuple[int, ...]
    repeats: tuple[int, ...]
    false_positives: tuple[int, ...]


def score(expected: Sequence[Expected], reported: Sequence[Reported]) -> CaseScore:
    pairs = sorted(
        (distance, problem, finding)
        for problem, one in enumerate(expected)
        for finding, other in enumerate(reported)
        if (distance := _distance(one, other)) is not None
    )
    hits: dict[int, int] = {}
    exact = set()
    # The nearest ones first.
    for distance, problem, finding in pairs:
        if problem not in hits and finding not in hits.values():
            hits[problem] = finding
            if distance == 0:
                exact.add(problem)
    right = set(hits.values())
    repeats = {finding for _, _, finding in pairs} - right
    return CaseScore(
        hits=hits,
        exact=frozenset(exact),
        missed=tuple(n for n in range(len(expected)) if n not in hits),
        repeats=tuple(sorted(repeats)),
        false_positives=tuple(
            n for n in range(len(reported)) if n not in right | repeats
        ),
    )


def _distance(expected: Expected, reported: Reported) -> int | None:
    """In lines. None: it is about something else."""
    if reported.path != expected.path or reported.category not in expected.categories:
        return None
    distance = max(expected.line - reported.line, reported.line - expected.end_line, 0)
    return distance if distance <= NEAR else None


@dataclass(frozen=True)
class Share:
    """``count`` of ``total``."""

    count: int
    total: int

    def __post_init__(self) -> None:
        if not 0 <= self.count <= self.total:
            raise ValueError("a part cannot be larger than the whole")

    @property
    def value(self) -> float | None:
        """None: of nothing there is no share."""
        return self.count / self.total if self.total else None

    def interval(self) -> tuple[float, float] | None:
        """Wilson, 95 percent. The usual formula (value +- error) is wrong for few
        cases: for 3 of 3 it would say "100 percent, for sure"."""
        value = self.value
        if value is None:
            return None
        square = _Z * _Z
        middle = value + square / (2 * self.total)
        half = _Z * math.sqrt(
            value * (1 - value) / self.total + square / (4 * self.total**2)
        )
        scale = 1 + square / self.total
        # What is left over from rounding must not lead out of 0 to 1.
        return max((middle - half) / scale, 0.0), min((middle + half) / scale, 1.0)

    def __str__(self) -> str:
        value, interval = self.value, self.interval()
        if value is None or interval is None:
            return "- (0/0)"
        low, high = interval
        return (
            f"{value:.0%} ({self.count}/{self.total}, 95% CI {low:.0%} to {high:.0%})"
        )


def percentile(values: Sequence[float], percent: int) -> float | None:
    """The nearest rank: always one of the values, never something in between."""
    if not 0 < percent <= 100:
        raise ValueError("percent has to be above 0 and at most 100")
    if not values:
        return None
    return sorted(values)[math.ceil(len(values) * percent / 100) - 1]


def mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None
