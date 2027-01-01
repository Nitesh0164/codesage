"""Tests for the changed functions of a pull request: written, checked, stored.

    1. which functions                     (``app.testgen.targets``)
    2. one call to the model for each      (``app.testgen.generate``)
    3. stored without secrets, or why there is none

**The review is finished before this begins, and nothing in here can change that.**
Every error ends here, as its kind in the log. If it was one of the model, what was
written before it is stored.

**Permission is asked before each function** and once more before anything is stored. If
it has ended, nothing is stored at all: consent that was withdrawn stops everything. A
budget or the switch for the AI only ends the writing.

**Nothing simulated becomes a test.** If one answer came from no model, every function
of the run says so, also those before it.

Nothing is run here. A redacted test may not even work: where a password was, there is a
mark, and the validator refuses it if it is asked again.
"""

import ast
import asyncio
import secrets
import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.github.pulls import StillAllowed
from app.llm.client import LlmClient
from app.llm.types import LlmRefusal
from app.models import NoTestReason
from app.repositories.context import SystemContext
from app.repositories.findings import Stored
from app.repositories.generated_tests import NewTest, add_tests
from app.repositories.usage_ledger import tokens_of_run
from app.review.agent import Ask, Limits
from app.review.redaction import redact
from app.services.pull_reader import PreparedFile, PreparedReview
from app.services.reviewer import run_limits
from app.testgen.generate import (
    GeneratedTest,
    NoTest,
    NotGenerated,
    Result,
    TestWriter,
)
from app.testgen.targets import (
    StyleHints,
    Target,
    find_targets,
    parse_python,
    style_hints,
)

log = structlog.get_logger(__name__)

WRITING = SystemContext("test_writing")

# For all calls together. The run has a time limit of its own, and the review needs most
# of it.
WRITING_SECONDS = 180.0

_NO_HINTS = StyleHints()
# In these cases no model was asked.
_NEVER_ASKED = frozenset({NoTest.NO_ROOM, NoTest.NOT_ASKED, NoTest.SIMULATED})


class AiTestWriter:
    """What the worker calls after a review (``run_processing.AfterReview``)."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client: LlmClient,
        settings: Settings,
    ) -> None:
        self._sessions = session_factory
        self._client = client
        self._limits = run_limits(settings)

    async def write(
        self, prepared: PreparedReview, *, still_allowed: StillAllowed, seconds: float
    ) -> int:
        async with self._sessions() as session:
            used = await tokens_of_run(session, WRITING, prepared.target.run_id)
        # What the database knows, not what the agent has counted: a call whose usage
        # is not known is in there with everything it may have used. The steps are not
        # shared: they limit how often the agent looks around, and here each function
        # gets one call (``MAX_TARGETS``).
        left = replace(
            self._limits,
            input_per_run=max(0, self._limits.input_per_run - used.input_tokens),
            output_per_run=max(0, self._limits.output_per_run - used.output_tokens),
        )
        # Only from the test files of this pull request: others would have to be asked
        # from GitHub.
        hints = await asyncio.to_thread(_hints, prepared.files)
        return await write_tests(
            self._sessions,
            prepared,
            self._client.ask,
            left=left,
            still_allowed=still_allowed,
            hints=hints,
            seconds=min(seconds, WRITING_SECONDS),
        )


def _hints(files: Sequence[PreparedFile]) -> StyleHints:
    return style_hints(
        {
            file.change.path: file.text
            for file in files
            if file.change.path.rpartition("/")[2].startswith("test_")
        }
    )


async def write_tests(
    session_factory: async_sessionmaker[AsyncSession],
    prepared: PreparedReview,
    ask: Ask,
    *,
    left: Limits,
    still_allowed: StillAllowed,
    hints: StyleHints = _NO_HINTS,
    seconds: float = WRITING_SECONDS,
) -> int:
    """How many tests were stored. Raises nothing but a cancellation.

    ``left``: what the review has not used of the tokens of its run. The run has to be
    ``running`` still.
    """
    try:
        return await _write(
            session_factory, prepared, ask, left, still_allowed, hints, seconds
        )
    except Exception as error:
        # Its text may quote the code.
        problem = type(error).__name__
    log.warning(
        "test_writing_failed",
        review_run_id=prepared.target.run_id,
        error_type=problem,
    )
    return 0


async def _write(
    session_factory: async_sessionmaker[AsyncSession],
    prepared: PreparedReview,
    ask: Ask,
    left: Limits,
    still_allowed: StillAllowed,
    hints: StyleHints,
    seconds: float,
) -> int:
    run_id = prepared.target.run_id
    # Parsing keeps the processor busy, and the worker has other jobs.
    targets = await asyncio.to_thread(find_targets, prepared.files)
    if not targets:
        return 0
    writer = TestWriter(
        ask,
        limits=left,
        repository_id=prepared.target.repository_id,
        review_run_id=run_id,
        # New every time: nobody can write it into a file beforehand.
        marker=secrets.token_hex(16),
    )
    results = await _ask_for_each(
        writer, run_id, targets, still_allowed, hints, seconds
    )
    if results is None or not await still_allowed():
        log.info("test_writing_not_allowed", review_run_id=run_id)
        return 0
    rows = await asyncio.to_thread(_rows, results, prepared.files)
    async with session_factory() as session, session.begin():
        stored = await add_tests(session, WRITING, run_id, rows)
    generated = sum(row.code is not None for row in rows)
    log.info(
        "tests_written",
        review_run_id=run_id,
        outcome=stored.value,
        targets=len(rows),
        generated=generated,
        not_generated=_counted(row.reason.value for row in rows if row.reason),
        rejected=_counted(
            one.rejected.reason.value
            for one in results
            if isinstance(one, NotGenerated) and one.rejected
        ),
    )
    return generated if stored is Stored.STORED else 0


async def _ask_for_each(
    writer: TestWriter,
    run_id: int,
    targets: Sequence[Target],
    still_allowed: StillAllowed,
    hints: StyleHints,
    seconds: float,
) -> list[Result] | None:
    """One for each target. None: it is not allowed any more."""
    end = time.monotonic() + seconds
    results: list[Result] = []
    for target in targets:
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        if not await still_allowed():
            return None
        result = await _ask_for_one(writer, run_id, target, hints, remaining)
        results.append(result)
        if isinstance(result, GeneratedTest):
            continue
        if result.reason is NoTest.SIMULATED:
            # Half a real result would look like a whole one.
            return [NotGenerated(one, NoTest.SIMULATED) for one in targets]
        if result.cause is LlmRefusal.NOT_AUTHORIZED:
            return None
        if result.reason is NoTest.NO_ANSWER:
            # The next one would most likely end in the same way, and a failure is paid
            # for in full.
            break
    for target in targets[len(results) :]:
        results.append(NotGenerated(target, NoTest.NOT_ASKED))
    return results


async def _ask_for_one(
    writer: TestWriter, run_id: int, target: Target, hints: StyleHints, seconds: float
) -> Result:
    """An error, or no time left, is no answer: the tests before it are kept."""
    try:
        async with asyncio.timeout(seconds):
            # One at a time, because of the question before each. The writer counts its
            # calls and tokens over all of them.
            written = await writer.generate([target], hints)
        return written.results[0]
    except Exception as error:
        problem = type(error).__name__
    log.warning("test_not_written", review_run_id=run_id, error_type=problem)
    return NotGenerated(target, NoTest.NO_ANSWER)


def _rows(results: Sequence[Result], files: Sequence[PreparedFile]) -> list[NewTest]:
    texts = {file.change.path: file.text for file in files}
    return [_row(one, texts) for one in results]


def _row(result: Result, texts: Mapping[str, str]) -> NewTest:
    target = result.target
    line = _line_of(target.name, texts[target.path])
    if isinstance(result, GeneratedTest):
        return NewTest(
            path=target.path,
            name=target.name,
            line=line,
            attempts=1,
            # The model saw no secret. It may have made up something that is one.
            code=redact(result.code).text,
        )
    asked = result.reason not in _NEVER_ASKED and not isinstance(
        result.cause, LlmRefusal
    )
    return NewTest(
        path=target.path,
        name=target.name,
        line=line,
        attempts=int(asked),
        reason=NoTestReason(result.reason.value),
    )


def _line_of(target: str, text: str) -> int:
    """Of its ``def``. Of two with the same name Python keeps the last."""
    owner, _, name = target.rpartition(".")
    tree = parse_python(text)
    body = tree.body if tree else []
    if owner:
        body = [
            inner
            for node in body
            if isinstance(node, ast.ClassDef) and node.name == owner
            for inner in node.body
        ]
    lines = [
        node.lineno
        for node in body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name == name
    ]
    # There is one: the target was found in the same text.
    return lines[-1]


def _counted(words: Iterable[str]) -> dict[str, int]:
    return dict(sorted(Counter(words).items()))
