"""What a review says about one place in the code.

The shape that everybody shares who finds something (the model, ruff, bandit)
and everybody who shows it (the database, the comment, the dashboard).

``title``, ``message`` and ``suggestion`` may quote the repository. They are left
out of ``repr``, so that no log line holds code by accident.
"""

from dataclasses import dataclass, field
from enum import StrEnum


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Category(StrEnum):
    BUG = "bug"
    SECURITY = "security"
    PERFORMANCE = "performance"
    MAINTAINABILITY = "maintainability"


class Source(StrEnum):
    MODEL = "model"
    RUFF = "ruff"
    BANDIT = "bandit"


@dataclass(frozen=True)
class Finding:
    path: str
    # In the new version of the file, from 1. ``end_line`` is included.
    line: int
    end_line: int
    severity: Severity
    category: Category
    source: Source
    # How sure it is, from 0 to 1.
    confidence: float
    title: str = field(repr=False)
    message: str = field(repr=False)
    # What would replace the lines ``line`` to ``end_line``.
    suggestion: str | None = field(default=None, repr=False)
    # Of the tool, for example "S608". None for the model.
    rule: str | None = None
