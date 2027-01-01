"""The review itself: the tools, the model, one list of findings, stored.

    1. ruff and bandit read the changed files            (on this machine)
    2. the model reviews them, with its tools            (``app.review.agent``)
    3. one list out of both                              (``app.review.merge``)
    4. stored, with at most five redacted lines each

**Nothing simulated is stored or shown.** With the AI switched off the answers come
from a stand-in. The run then ends as ``ai_off``, and says nothing about the code.

**An incomplete review says so.** If the budget ends in the middle, what was found
stays, and the run knows how many files were left out. If not a single file was
reviewed, it is no review, whatever ruff and bandit have found.
"""

import asyncio
import secrets
import time
from collections.abc import Mapping, Sequence

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.github.errors import GitHubAppError, PermissionEndedError
from app.llm.client import LlmClient
from app.llm.types import LlmFailure, LlmRefusal, ToolCall
from app.models import RunEnd
from app.models import ToolName as StoredToolName
from app.models import ToolOutcome as StoredOutcome
from app.models.finding import MAX_SNIPPET, MAX_SNIPPET_LINES
from app.repositories.context import SystemContext
from app.repositories.findings import (
    NewFinding,
    NewToolCall,
    Stored,
    add_findings,
    add_tool_call,
)
from app.repositories.run_processing import RunTarget, note_coverage
from app.review.agent import AgentFile, AgentResult, Limits, ReviewAgent
from app.review.filters import Skip
from app.review.findings import Finding
from app.review.merge import Dropped, fingerprint, merge
from app.review.redaction import LONG_LINE
from app.review.static_analysis import AnalysisResult, analyse
from app.review.tools import Toolbox, ToolEnd, ToolOutcome, ToolRecord
from app.services.publisher import Reviewed
from app.services.pull_reader import NOTHING_CHANGED, PreparedFile, PreparedReview
from app.services.run_processing import ReadFile

log = structlog.get_logger(__name__)

REVIEW = SystemContext("reviewer")

# For each of the two tools.
ANALYSIS_SECONDS = 30.0

# Why a file was skipped although there is nothing in it to review. All other reasons
# depend on what the author writes ("generated", a folder called "vendor", a change
# too large to show): with them somebody could hide code from the review.
_NOTHING_TO_SEE = frozenset(
    {Skip.NOT_PYTHON.value, Skip.REMOVED.value, NOTHING_CHANGED}
)

_RAN = {ToolEnd.OK: StoredOutcome.OK, ToolEnd.CUT: StoredOutcome.OK}


def run_limits(settings: Settings) -> Limits:
    """Of one run, everything in it together."""
    return Limits(
        max_steps=settings.llm_agent_max_steps,
        input_per_call=settings.llm_max_input_tokens_per_call,
        input_per_run=settings.llm_max_input_tokens_per_run,
        output_per_call=settings.llm_max_output_tokens_per_call,
        output_per_run=settings.llm_max_output_tokens_per_run,
    )


class AiReviewer:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client: LlmClient,
        settings: Settings,
        *,
        analysis_seconds: float = ANALYSIS_SECONDS,
    ) -> None:
        self._sessions = session_factory
        self._client = client
        self._analysis_seconds = analysis_seconds
        self._limits = run_limits(settings)

    async def review(
        self, prepared: PreparedReview, read_file: ReadFile
    ) -> RunEnd | Reviewed:
        target = prepared.target
        files = prepared.files
        analysis = await analyse(
            {file.change.path: file.text for file in files},
            timeout=self._analysis_seconds,
        )
        # New for every review: nobody can write it into a file beforehand.
        marker = secrets.token_hex(16)
        reading = _Reading(read_file)
        toolbox = Toolbox(prepared, analysis, reading.fetch, marker=marker)
        result = await self._ask(toolbox, reading, files, analysis, target, marker)

        # Also a file that the model has seen only a part of: what had no room, or was
        # on a line too long to be shown, could be the worst of it.
        whole = {
            file.change.path
            for file in files
            if not file.context.omitted and LONG_LINE not in file.context.redactions
        }
        left_out = len(files) - len(result.covered & whole)
        log.info(
            "review_by_model",
            review_run_id=target.run_id,
            calls=result.calls,
            files_reviewed=len(result.covered),
            files_left_out=left_out,
            findings=len(result.findings),
            invalid=dict(result.invalid),
            unusable_answers=result.unusable_answers,
            stopped_by=_word(result.stopped_by),
            analysis_failed=sorted(analysis.failed),
        )
        end = _end_of(result)
        if end is not None:
            return end
        commentable = {
            file.change.path: file.context.commentable_lines for file in files
        }
        findings, hidden = await self._store(
            toolbox, files, commentable, analysis, result, target, left_out
        )
        return Reviewed(
            head_sha=prepared.pull.head_sha,
            findings=findings,
            hidden=hidden,
            files_reviewed=len(result.covered),
            files_left_out=left_out,
            files_skipped=sum(prepared.skipped.values()),
            complete=not left_out
            and not result.invalid
            and not result.unusable_answers
            and not analysis.failed
            and not analysis.unread
            and set(prepared.skipped) <= _NOTHING_TO_SEE,
            commentable=commentable,
        )

    async def _ask(
        self,
        toolbox: Toolbox,
        reading: "_Reading",
        files: Sequence[PreparedFile],
        analysis: AnalysisResult,
        target: RunTarget,
        marker: str,
    ) -> AgentResult:
        async def run_tool(step: int, call: ToolCall) -> ToolOutcome:
            started = time.monotonic()
            outcome = await toolbox.run(call)
            duration_ms = round((time.monotonic() - started) * 1000)
            await self._trace(target.run_id, step, outcome.record, duration_ms)
            # The model only hears that it did not work. But without permission, or
            # without GitHub, the review is over.
            reading.raise_if_over()
            return outcome

        agent = ReviewAgent(
            self._client.ask,
            toolbox,
            run_tool,
            limits=self._limits,
            repository_id=target.repository_id,
            review_run_id=target.run_id,
            marker=marker,
        )
        return await agent.review(
            [
                AgentFile(
                    file.change.path,
                    file.context.text,
                    file.context.commentable_lines,
                    file.context.omitted,
                )
                for file in files
            ],
            analysis.findings,
        )

    async def _trace(
        self, run_id: int, step: int, record: ToolRecord, duration_ms: int
    ) -> None:
        outcome = _RAN.get(record.end, StoredOutcome.REFUSED)
        if record.end is ToolEnd.FAILED:
            outcome = StoredOutcome.FAILED
        lines = None
        if record.line_start is not None and record.line_end is not None:
            lines = (record.line_start, record.line_end)
        ran = outcome is StoredOutcome.OK
        call = NewToolCall(
            step=step,
            tool=StoredToolName(record.name.value),
            outcome=outcome,
            duration_ms=duration_ms,
            path=record.path if ran else None,
            lines=lines if ran else None,
            result_sha256=record.output_sha256 if ran else None,
        )
        async with self._sessions() as session, session.begin():
            if not await add_tool_call(session, REVIEW, run_id, call):
                # Somebody has ended the run: a newer push, most likely.
                raise PermissionEndedError

    async def _store(
        self,
        toolbox: Toolbox,
        files: Sequence[PreparedFile],
        commentable: Mapping[str, frozenset[int]],
        analysis: AnalysisResult,
        result: AgentResult,
        target: RunTarget,
        left_out: int,
    ) -> tuple[tuple[NewFinding, ...], int]:
        """What is shown, and how many findings were too many."""
        merged = merge(
            result.findings,
            analysis.findings,
            commentable=commentable,
            changed={
                file.change.path: file.change.added_lines
                & commentable[file.change.path]
                for file in files
            },
        )
        rows = tuple([await _with_lines(finding, toolbox) for finding in merged.kept])
        async with self._sessions() as session, session.begin():
            stored = await add_findings(session, REVIEW, target.run_id, rows)
            if stored is not Stored.STORED:
                raise PermissionEndedError
            await note_coverage(
                session,
                REVIEW,
                target.run_id,
                reviewed=len(result.covered),
                left_out=left_out,
            )
        log.info(
            "findings_stored",
            review_run_id=target.run_id,
            findings=len(rows),
            dropped=dict(merged.dropped),
        )
        return rows, merged.dropped[Dropped.TOO_MANY]


class _Reading:
    """Remembers what the tools swallow: an error that ends the review."""

    def __init__(self, read_file: ReadFile) -> None:
        self._read_file = read_file
        self._over: GitHubAppError | None = None

    async def fetch(self, path: str) -> str | None:
        try:
            return await self._read_file(path)
        except GitHubAppError as error:
            self._over = error
            raise

    def raise_if_over(self) -> None:
        if self._over is not None:
            raise self._over


async def _with_lines(finding: Finding, toolbox: Toolbox) -> NewFinding:
    lines = await toolbox.lines_of(finding.path)

    def cut() -> NewFinding:
        last = min(finding.end_line, finding.line + MAX_SNIPPET_LINES - 1)
        # Other line breaks than ours would make more lines of it.
        snippet = "\n".join(
            line.replace("\r", " ") for line in lines[finding.line - 1 : last]
        )
        first = lines[finding.line - 1] if finding.line <= len(lines) else ""
        return NewFinding(
            finding,
            fingerprint(finding, first),
            snippet.replace("\x00", "")[:MAX_SNIPPET],
        )

    return await asyncio.to_thread(cut)


def _end_of(result: AgentResult) -> RunEnd | None:
    """None: there is a review, perhaps not of every file."""
    if result.simulated:
        return RunEnd.AI_OFF
    stopped = result.stopped_by
    if stopped is LlmRefusal.NOT_AUTHORIZED:
        return RunEnd.NOT_AUTHORIZED
    if result.covered:
        return None
    if isinstance(stopped, LlmRefusal):
        return RunEnd.AI_UNAVAILABLE
    if stopped is None and not result.unusable_answers:
        # Not one file had room.
        return RunEnd.TOO_LARGE
    return RunEnd.AI_FAILED


def _word(stopped: LlmRefusal | LlmFailure | None) -> str | None:
    if stopped is None:
        return None
    return (stopped.outcome if isinstance(stopped, LlmFailure) else stopped).value
