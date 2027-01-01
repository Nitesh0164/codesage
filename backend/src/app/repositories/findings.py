"""Queries for what a review found (``findings``) and looked at (``tool_calls``).

Writing is for the system, and only while the run is ``running``: a run that was
ended meanwhile (a newer push, the sweep) gets nothing any more.

Reading is for a user with the ``RepoGrant`` of the repository. Here, too, a run
counts only under the installation the repository belongs to NOW (see
``review_runs.runs_of_grant``). A run of another repository is an empty answer, the same
as a run that does not exist.

**Everything is checked before it is sent to the database.** Its constraints say the
same, but inside their error is the whole row, and with it code. Ours name the field.

Nothing here commits.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Select, exists, func, insert, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    ReviewRun,
    ReviewRunStatus,
    StoredFinding,
    ToolCallRecord,
    ToolName,
    ToolOutcome,
)
from app.models.finding import (
    MAX_MESSAGE,
    MAX_PATH,
    MAX_RULE,
    MAX_SNIPPET,
    MAX_SNIPPET_LINES,
    MAX_SUGGESTION,
    MAX_TITLE,
)
from app.repositories.context import RepoGrant, SystemContext, require_grant
from app.repositories.review_runs import runs_of_grant
from app.review.findings import Category, Finding, Severity, Source
from app.review.merge import MAX_FINDINGS

_MAX_INTEGER = 2**31 - 1
_SHA256 = re.compile(r"[0-9a-f]{64}")
_NOT_STORABLE = re.compile("[\x00\ud800-\udfff]")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")


class InvalidRecordError(ValueError):
    """Names the field that cannot be stored, never its value."""


@dataclass(frozen=True)
class NewFinding:
    finding: Finding
    fingerprint: str
    # The lines it is about, redacted. At most five; whoever makes it cuts it.
    snippet: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class NewToolCall:
    """``path`` and the lines are those the tool really read, not what the model
    asked for. None of them for a refused call."""

    step: int
    tool: ToolName
    outcome: ToolOutcome
    duration_ms: int
    path: str | None = None
    lines: tuple[int, int] | None = None
    result_sha256: str | None = None


class Stored(StrEnum):
    STORED = "stored"
    # This run has findings already. They stay as they are.
    ALREADY_THERE = "already_there"
    NOT_RUNNING = "not_running"


def _require(ctx: object) -> SystemContext:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
    return ctx


# --- Writing --------------------------------------------------------------------------


async def add_findings(
    session: AsyncSession,
    ctx: SystemContext,
    run_id: int,
    findings: Sequence[NewFinding],
) -> Stored:
    """All findings of a run, in the order they are shown in. Once per run.

    Without any finding there is no row, and nothing that a second call could see.
    """
    _require(ctx)
    if len(findings) > MAX_FINDINGS:
        raise InvalidRecordError("too many findings")
    rows = [_finding_row(run_id, new) for new in findings]
    # The lock makes a second call wait, and also whoever wants to end the run. It
    # lets a key through, so tool calls can still be written.
    running = await session.execute(
        select(ReviewRun.id)
        .where(ReviewRun.id == run_id, ReviewRun.status == ReviewRunStatus.RUNNING)
        .with_for_update(key_share=True)
    )
    if running.scalar_one_or_none() is None:
        return Stored.NOT_RUNNING
    # A statement of its own: it sees what was committed while the first one waited.
    there = await session.execute(
        select(exists().where(StoredFinding.review_run_id == run_id))
    )
    if there.scalar_one():
        return Stored.ALREADY_THERE
    if rows:
        await session.execute(insert(StoredFinding).values(rows))
    return Stored.STORED


async def add_tool_call(
    session: AsyncSession, ctx: SystemContext, run_id: int, call: NewToolCall
) -> bool:
    """False: the run is not under way (any more), and nothing was written."""
    _require(ctx)
    row = _tool_call_row(call)
    columns = ToolCallRecord.__table__.c
    added = await session.execute(
        insert(ToolCallRecord)
        .from_select(
            ["review_run_id", *row],
            select(
                ReviewRun.id,
                *(literal(value, columns[name].type) for name, value in row.items()),
            ).where(
                ReviewRun.id == run_id, ReviewRun.status == ReviewRunStatus.RUNNING
            ),
        )
        .returning(ToolCallRecord.id)
    )
    return added.scalar_one_or_none() is not None


async def purge_code(
    session: AsyncSession, ctx: SystemContext, *, before: datetime
) -> int:
    """Delete what quotes the repository from every finding made before then.

    The rest of the row stays. Returns how many there were."""
    _require(ctx)
    purged = await session.execute(
        update(StoredFinding)
        .where(
            StoredFinding.code_purged_at.is_(None), StoredFinding.created_at < before
        )
        .values(
            title=None,
            message=None,
            suggestion=None,
            snippet=None,
            code_purged_at=func.now(),
        )
        .returning(StoredFinding.id)
        .execution_options(synchronize_session=False)
    )
    return len(purged.all())


async def known_fingerprints(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    repository_id: int,
    installation_id: int,
    pull_request_number: int,
) -> frozenset[str]:
    """What completed reviews of this pull request have said already.

    Not what others found: a review that failed or was replaced told nobody."""
    _require(ctx)
    found = await session.execute(
        select(StoredFinding.fingerprint)
        .distinct()
        .join(ReviewRun, ReviewRun.id == StoredFinding.review_run_id)
        .where(
            ReviewRun.repository_id == repository_id,
            ReviewRun.installation_id == installation_id,
            ReviewRun.pull_request_number == pull_request_number,
            ReviewRun.status == ReviewRunStatus.COMPLETED,
        )
    )
    return frozenset(found.scalars())


# --- Reading, for a user --------------------------------------------------------------


async def list_findings(
    session: AsyncSession, ctx: RepoGrant, run_id: int
) -> list[StoredFinding]:
    """The findings of one run of the grant's repository, the most important first.

    Any permission will do. Without a limit: a run has at most ``MAX_FINDINGS``."""
    grant = require_grant(session, ctx)
    found = await session.execute(
        _run(grant, run_id)
        .join(StoredFinding, StoredFinding.review_run_id == ReviewRun.id)
        .with_only_columns(StoredFinding)
        .order_by(StoredFinding.id)
    )
    return list(found.scalars())


async def list_tool_calls(
    session: AsyncSession, ctx: RepoGrant, run_id: int
) -> list[ToolCallRecord]:
    """What the model looked at in one run of the grant's repository, in order."""
    grant = require_grant(session, ctx)
    found = await session.execute(
        _run(grant, run_id)
        .join(ToolCallRecord, ToolCallRecord.review_run_id == ReviewRun.id)
        .with_only_columns(ToolCallRecord)
        .order_by(ToolCallRecord.id)
    )
    return list(found.scalars())


def _run(grant: RepoGrant, run_id: int) -> Select[tuple[int]]:
    if type(run_id) is not int:
        raise TypeError("a run id is a number")
    return runs_of_grant(grant).where(ReviewRun.id == run_id)


# --- Checks ---------------------------------------------------------------------------


def _finding_row(run_id: int, new: NewFinding) -> dict[str, object]:
    finding = new.finding
    _check_lines("line", finding.line, finding.end_line)
    _check("severity", type(finding.severity) is Severity)
    _check("category", type(finding.category) is Category)
    _check("source", type(finding.source) is Source)
    # Also False for NaN.
    _check("confidence", 0 <= finding.confidence <= 1)
    _check("fingerprint", _is_sha256(new.fingerprint))
    _check_text("path", finding.path, MAX_PATH)
    _check_text("title", finding.title, MAX_TITLE)
    _check_text("message", finding.message, MAX_MESSAGE)
    if finding.rule is not None:
        _check_text("rule", finding.rule, MAX_RULE)
    if finding.suggestion is not None:
        # An empty one is a proposal to delete the lines.
        _check_text("suggestion", finding.suggestion, MAX_SUGGESTION, least=0)
    if new.snippet is not None:
        _check_text("snippet", new.snippet, MAX_SNIPPET, least=0)
        breaks = len(_LINE_BREAK.findall(new.snippet))
        _check("snippet", breaks < MAX_SNIPPET_LINES)
    return {
        "review_run_id": run_id,
        "path": finding.path,
        "line": finding.line,
        "end_line": finding.end_line,
        "severity": finding.severity.value,
        "category": finding.category.value,
        "source": finding.source.value,
        "confidence": finding.confidence,
        "rule": finding.rule,
        "title": finding.title,
        "message": finding.message,
        "suggestion": finding.suggestion,
        "snippet": new.snippet,
        "fingerprint": new.fingerprint,
    }


def _tool_call_row(call: NewToolCall) -> dict[str, object]:
    _check("step", _is_count(call.step) and call.step > 0)
    _check("tool", type(call.tool) is ToolName)
    _check("outcome", type(call.outcome) is ToolOutcome)
    _check("duration_ms", _is_count(call.duration_ms))
    refused = call.outcome is ToolOutcome.REFUSED
    _check("tool", call.tool is not ToolName.UNKNOWN or refused)
    if call.path is not None:
        _check("path", not refused)
        _check_text("path", call.path, MAX_PATH)
    start, end = call.lines or (None, None)
    if start is not None and end is not None:
        _check("lines", call.path is not None)
        _check_lines("lines", start, end)
    if call.outcome is ToolOutcome.OK:
        _check("result_sha256", _is_sha256(call.result_sha256))
    else:
        _check("result_sha256", call.result_sha256 is None)
    return {
        "step": call.step,
        "tool": call.tool.value,
        "path": call.path,
        "line_start": start,
        "line_end": end,
        "result_sha256": call.result_sha256,
        "outcome": call.outcome.value,
        "duration_ms": call.duration_ms,
    }


def _check(name: str, holds: bool) -> None:
    if not holds:
        raise InvalidRecordError(f"{name} cannot be stored")


def _check_text(name: str, value: str, most: int, *, least: int = 1) -> None:
    _check(name, type(value) is str and least <= len(value) <= most)
    # PostgreSQL has no zero character, and half a character is no text.
    _check(name, not _NOT_STORABLE.search(value))


def _check_lines(name: str, start: int, end: int) -> None:
    _check(name, _is_count(start) and _is_count(end) and 0 < start <= end)


def _is_count(value: object) -> bool:
    # `type(...) is int`: True is an int in Python.
    return type(value) is int and 0 <= value <= _MAX_INTEGER


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None
