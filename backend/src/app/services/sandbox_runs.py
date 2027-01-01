"""Runs the generated tests of a finished review in the sandbox, and stores how each
one ended.

    1. is Docker there, with all that is needed?   otherwise nothing is taken
    2. take the tests                              (written down before anything starts)
    3. the files they need, at the reviewed commit (GitHub, one by one)
    4. run, repair once, run again, verdict        (``app.sandbox.execute``)
    5. store it, if it is still allowed

**One question decides everything: ``may_run_tests``.** It is asked in the database
before every container, before every request to GitHub, by the client before every call
to the model, and before anything is stored. If it cannot be answered, that is a no.

**GitHub decides whether the repository is private.** What our database says about that
can be old. So GitHub is asked before the tests are taken, and once more directly before
the first container that sees the code. Only a clear "private" is a yes. "Public" ends
the approval of the repository as well.

**A run is executed once.** What was taken and not finished, because of a stop, a crash
or a time limit, is ``interrupted`` and stays so. Repairs cost money, and a test that
brings the worker down would do it again.

**Nothing in here commits a test or writes to GitHub.**
"""

import ast
import asyncio
import hashlib
import secrets
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.github.app_auth import GitHubAppAuth
from app.github.errors import (
    GitHubAppAuthenticationError,
    GitHubAppError,
    PermissionEndedError,
)
from app.github.pulls import (
    GitHubPulls,
    StillAllowed,
    Visibility,
    pull_scope,
    visibility_scope,
)
from app.llm.client import CALL_TIMEOUT
from app.models import SandboxLimit, SandboxOutcome, SandboxReason
from app.models.sandbox_execution import MAX_OUTPUT
from app.repositories.budget_reserve import database_now
from app.repositories.context import SystemContext
from app.repositories.installations import EventClock
from app.repositories.review_runs import may_run_tests
from app.repositories.sandbox_executions import (
    Attempt,
    SandboxRun,
    TakenTest,
    finish_attempts,
    interrupt_overdue,
    interrupt_run,
    runs_with_tests,
    take_tests,
)
from app.repositories.usage_ledger import tokens_of_run
from app.review.agent import Ask, Limits
from app.review.context import FileContext
from app.review.diff import (
    ChangedFile,
    DiffLine,
    FileStatus,
    Hunk,
    LineKind,
    is_safe_path,
)
from app.review.filters import is_secret_file
from app.review.redaction import MARK, redact
from app.sandbox.engine import Engine, EngineError
from app.sandbox.execute import Executed, Job, Judged, Reason, Sandbox, clean, judge
from app.sandbox.junit import CaseResult, Outcome
from app.sandbox.requirements import read_requirements
from app.sandbox.runner import End, MayExecute, Ran, Runner
from app.sandbox.source import remove_old_folders
from app.sandbox.specs import (
    INSTALL_SECONDS,
    LABEL,
    NETWORK,
    TEST_SECONDS,
    ContainerSpec,
    SandboxConfig,
    import_root,
    runtime_for,
)
from app.services.pull_reader import MAX_FILE_BYTES, PreparedFile
from app.services.visibility import record_public
from app.testgen.generate import (
    GeneratedTest,
    NoTest,
    NotGenerated,
    Result,
    TestWriter,
    file_name,
)
from app.testgen.targets import (
    MAX_TARGETS,
    Target,
    find_targets,
    module_name,
    parse_python,
)
from app.testgen.validator import Rejected, validate

log = structlog.get_logger(__name__)

SANDBOX = SystemContext("sandbox_runs")

# A review that ended longer ago is not followed up: who would still look at it?
MAX_WAIT = timedelta(hours=2)
# For all files that are fetched.
SOURCE_TIMEOUT = timedelta(minutes=5)
# For the question whether the repository is private, with the token for it.
VISIBILITY_TIMEOUT = timedelta(minutes=1)
# For one container besides its own limit: made, started, read, removed.
_AROUND_A_CONTAINER = timedelta(seconds=30)
# More than all limits below it together, so it only ends what hangs.
EXECUTION_TIMEOUT = (
    SOURCE_TIMEOUT
    + VISIBILITY_TIMEOUT
    + timedelta(seconds=INSTALL_SECONDS)
    + _AROUND_A_CONTAINER
    + MAX_TARGETS
    * (2 * (timedelta(seconds=TEST_SECONDS) + _AROUND_A_CONTAINER) + CALL_TIMEOUT)
)
# Nobody works on it any more then. The same goes for a folder.
STUCK_AFTER = EXECUTION_TIMEOUT + timedelta(minutes=10)
# To write down the end while the worker is being stopped.
LAST_WORDS = timedelta(seconds=5)

# Each one is a request to GitHub, also for a file that is not there.
MAX_READS = 80
REQUIREMENTS = "requirements.txt"

BUSY = "busy"
NO_DOCKER = "no_docker"
NOT_WAITING = "not_waiting"
NOT_ALLOWED = "not_allowed"
DONE = "done"
NO_SOURCE = "no_source"
INTERRUPTED = "interrupted"
# Somebody has closed it while we worked.
TAKEN_OVER = "taken_over"

_LIMITS = {End.TIMED_OUT: SandboxLimit.TIME, End.OUT_OF_MEMORY: SandboxLimit.MEMORY}


class _TakenOverError(Exception):
    """The sweep has closed the rows: this took far too long."""


class SandboxRuns:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        *,
        connect: Callable[[], Engine],
        auth: GitHubAppAuth,
        pulls: GitHubPulls,
        ask: Ask,
        text_version: str,
        work_root: Path | None = None,
        timeout: timedelta = EXECUTION_TIMEOUT,
        poll_seconds: float | None = None,
    ) -> None:
        """``connect`` asks Docker at once and may raise ``EngineError``.

        ``ask``: of a client for ``RunStage.SANDBOX``. ``work_root``: a folder that
        Docker sees under the same name."""
        if not timedelta(0) < timeout <= EXECUTION_TIMEOUT:
            raise ValueError("it has to end before it is taken for stuck")
        self._sessions = session_factory
        self._connect = connect
        self._engine: Engine | None = None
        self._auth = auth
        self._pulls = pulls
        self._ask = ask
        # The only version for which a consent counts.
        self._text_version = text_version
        self._config = SandboxConfig(runtime=runtime_for(settings.app_env))
        self._work_root = work_root or Path(tempfile.gettempdir())
        self._timeout = timeout
        self._poll = {} if poll_seconds is None else {"poll_seconds": poll_seconds}
        self._per_call = (
            settings.llm_max_input_tokens_per_call,
            settings.llm_max_output_tokens_per_call,
        )
        self._per_run = (
            settings.llm_max_input_tokens_per_run,
            settings.llm_max_output_tokens_per_run,
        )
        self._under_way = False

    # --- What waits, and what is left over -------------------------------------------

    async def next_waiting(self) -> int | None:
        """The oldest run that may be executed now."""
        async with self._sessions() as session:
            since = await self._since_when(session)
            after = 0
            # All of them: enough that may not be executed would hide the others.
            while found := await runs_with_tests(
                session, SANDBOX, finished_since=since, after=after
            ):
                for run in found:
                    if await self._may(session, run):
                        return run.run_id
                after = found[-1].run_id
        return None

    async def tidy(self) -> bool:
        """After a crash: rows, containers and folders. False: Docker is not there,
        or not all that is needed."""
        async with self._sessions() as session, session.begin():
            now = await database_now(session, SANDBOX)
            left_open = await interrupt_overdue(
                session, SANDBOX, before=now - STUCK_AFTER
            )
        folders = await asyncio.to_thread(
            remove_old_folders,
            self._work_root,
            older_than_seconds=STUCK_AFTER.total_seconds(),
        )
        engine = await self._docker()
        containers = 0
        if engine is not None:
            try:
                containers = await Runner(engine, _nothing).sweep()
            except EngineError as error:
                self._lost(error)
        if left_open or folders or containers:
            log.warning(
                "sandbox_tidied",
                executions=left_open,
                folders=folders,
                containers=containers,
            )
        return self._engine is not None and await self._has_all(self._engine)

    async def _has_all(self, engine: Engine) -> bool:
        """Asked before a run is taken: without the image, the network or the runtime
        every test of it would be used up for nothing. Which one it is, is in the log.
        """
        config = self._config
        try:
            missing = await engine.missing(
                image=config.image, network=config.network, runtime=config.runtime
            )
        except EngineError as error:
            self._lost(error)
            return False
        if missing:
            log.error("sandbox_incomplete", missing=[need.value for need in missing])
        return not missing

    async def _docker(self) -> Engine | None:
        """None: not there, which is in the log. It is asked again the next time."""
        try:
            if self._engine is None:
                self._engine = await asyncio.to_thread(self._connect)
            # A sign of life. The connection may be from before Docker was stopped.
            await self._engine.find(f"{LABEL}=true")
        except EngineError as error:
            self._lost(error)
        return self._engine

    def _lost(self, error: EngineError) -> None:
        self._engine = None
        log.error("sandbox_docker_missing", problem=error.problem.value)

    async def _since_when(self, session: AsyncSession) -> datetime:
        return await database_now(session, SANDBOX) - MAX_WAIT

    async def _may(self, session: AsyncSession, run: SandboxRun) -> bool:
        return await may_run_tests(
            session,
            SANDBOX,
            run_id=run.run_id,
            repository_id=run.repository_id,
            current_version=self._text_version,
        )

    # --- One run ---------------------------------------------------------------------

    async def execute(self, run_id: int) -> str:
        """Returns what became of it, for the log. One at a time in this process."""
        if self._under_way:
            return BUSY
        self._under_way = True
        try:
            return await self._execute(run_id)
        finally:
            self._under_way = False

    async def _execute(self, run_id: int) -> str:
        engine = await self._docker()
        if engine is None or not await self._has_all(engine):
            return NO_DOCKER
        started = time.monotonic()
        async with self._sessions() as session, session.begin():
            since = await self._since_when(session)
            waiting = await runs_with_tests(
                session, SANDBOX, finished_since=since, only=run_id
            )
            if not waiting:
                return NOT_WAITING
            run = waiting[0]
            if not await self._may(session, run):
                return NOT_ALLOWED
        # Outside of a transaction: GitHub may take its time.
        seen = await self._visibility(run)
        if seen is Visibility.PUBLIC:
            return NOT_ALLOWED
        async with self._sessions() as session, session.begin():
            # Asked again, that was a while ago.
            if not await self._may(session, run):
                return NOT_ALLOWED
            tests = await take_tests(session, SANDBOX, run_id)
        if not tests:
            return NOT_WAITING

        end = INTERRUPTED
        try:
            if seen is Visibility.PRIVATE:
                end = await self._guarded(run, tests, engine)
            else:
                # Taken and closed. If it stayed, it would be the oldest one that
                # waits, again and again, and nobody else would get a turn.
                end = await self._close_all(run, tests, SandboxReason.NOT_ALLOWED)
        finally:
            if end == INTERRUPTED:
                # Also when this job is being cancelled: shielded, and not for long.
                await self._interrupt(run_id)
            log.info(
                "sandbox_run_ended",
                review_run_id=run_id,
                outcome=end,
                tests=len(tests),
                duration_ms=_since(started),
            )
        return end

    async def _interrupt(self, run_id: int) -> None:
        async def write() -> None:
            async with self._sessions() as session, session.begin():
                await interrupt_run(session, SANDBOX, run_id)

        writing = asyncio.create_task(write())
        try:
            await asyncio.shield(writing)
        except asyncio.CancelledError:
            await asyncio.wait({writing}, timeout=LAST_WORDS.total_seconds())
            raise

    async def _guarded(
        self, run: SandboxRun, tests: Sequence[TakenTest], engine: Engine
    ) -> str:
        """Every error becomes one of our words. Its text may hold code."""
        try:
            async with asyncio.timeout(self._timeout.total_seconds()):
                return await self._work(run, tests, engine)
        except Exception as error:
            problem = type(error).__name__
        log.warning("sandbox_run_failed", review_run_id=run.run_id, error_type=problem)
        return INTERRUPTED

    async def _work(
        self, run: SandboxRun, tests: Sequence[TakenTest], engine: Engine
    ) -> str:
        async def still_allowed() -> bool:
            return await self._still_allowed(run)

        async def may_execute(repository_id: int) -> bool:
            return repository_id == run.repository_id and await still_allowed()

        try:
            async with asyncio.timeout(SOURCE_TIMEOUT.total_seconds()):
                files = await self._files(run, tests, still_allowed)
        except PermissionEndedError:
            return await self._close_all(run, tests, SandboxReason.NOT_ALLOWED)
        except (GitHubAppError, TimeoutError) as error:
            log.warning(
                "sandbox_source_missing",
                review_run_id=run.run_id,
                error_type=type(error).__name__,
            )
            if isinstance(error, GitHubAppAuthenticationError):
                await self._forget_token(run)
            return await self._close_all(run, tests, SandboxReason.NO_SOURCE)

        ready = await asyncio.to_thread(_ready, tests, files)
        job = Job(
            repository_id=run.repository_id,
            run_id=run.run_id,
            files=files,
            requirements=files.get(REQUIREMENTS),
            tests=tuple(ready.values()),
        )

        async def is_private() -> bool:
            return await self._visibility(run) is Visibility.PRIVATE

        runner = _WatchedRunner(engine, may_execute, is_private, **self._poll)
        repair = _Repair(
            TestWriter(
                self._ask,
                limits=await self._left(run.run_id, len(ready)),
                repository_id=run.repository_id,
                review_run_id=run.run_id,
                # New every time: nobody can write it into a file beforehand.
                marker=secrets.token_hex(16),
            ),
            still_allowed,
            run.run_id,
        )
        sandbox = Sandbox(runner, self._config, self._work_root)
        executed = await sandbox.execute(job, repair)
        attempts = await asyncio.to_thread(
            _attempts, tests, ready, executed, runner, _hash_of(files)
        )
        return await self._store(run, tests, attempts, executed)

    async def _still_allowed(self, run: SandboxRun) -> bool:
        try:
            async with self._sessions() as session:
                return await self._may(session, run)
        except Exception as error:
            problem = type(error).__name__
        # Nobody knows, so: no.
        log.error("sandbox_gate_error", review_run_id=run.run_id, error_type=problem)
        return False

    async def _visibility(self, run: SandboxRun) -> Visibility | None:
        """What GitHub says now. None: no clear answer. "Public" is written down."""

        async def still_allowed() -> bool:
            return await self._still_allowed(run)

        try:
            async with asyncio.timeout(VISIBILITY_TIMEOUT.total_seconds()):
                token = await self._auth.get_installation_token(
                    run.github_installation_id,
                    visibility_scope(run.github_repository_id),
                )
                found = await self._pulls.get_visibility(
                    token,
                    github_repository_id=run.github_repository_id,
                    still_allowed=still_allowed,
                )
        except Exception as error:
            log.warning(
                "sandbox_visibility_unknown",
                review_run_id=run.run_id,
                error_type=type(error).__name__,
            )
            if isinstance(error, GitHubAppAuthenticationError):
                await self._forget_token(run)
            return None
        if found.visibility is Visibility.PUBLIC:
            await self._end_approval(run, found.updated_at)
        elif found.visibility is not Visibility.PRIVATE:
            log.warning("sandbox_not_private", review_run_id=run.run_id)
        return found.visibility

    async def _end_approval(self, run: SandboxRun, github_at: datetime) -> None:
        try:
            async with self._sessions() as session, session.begin():
                now = await database_now(session, SANDBOX)
                await record_public(
                    session,
                    SANDBOX,
                    github_installation_id=run.github_installation_id,
                    github_repository_id=run.github_repository_id,
                    clock=EventClock(github_at, now),
                    reference=f"review_run-{run.run_id}",
                    now=now,
                )
        except Exception as error:
            # It is not run anyway, and the next one asks again.
            problem = type(error).__name__
            log.error(
                "sandbox_approval_not_ended",
                review_run_id=run.run_id,
                error_type=problem,
            )

    async def _left(self, run_id: int, calls: int) -> Limits:
        """What the review has not used. The client counts once more, for every call."""
        async with self._sessions() as session:
            used = await tokens_of_run(session, SANDBOX, run_id)
        return Limits(
            # One repair for each test.
            max_steps=calls,
            input_per_call=self._per_call[0],
            input_per_run=self._per_run[0] - used.input_tokens,
            output_per_call=self._per_call[1],
            output_per_run=self._per_run[1] - used.output_tokens,
        )

    async def _forget_token(self, run: SandboxRun) -> None:
        try:
            await self._auth.invalidate_installation(run.github_installation_id)
        except Exception as error:
            # The cache is down. The token ends by itself within the hour.
            log.warning("token_not_forgotten", error_type=type(error).__name__)

    # --- Storing ---------------------------------------------------------------------

    async def _close_all(
        self, run: SandboxRun, tests: Sequence[TakenTest], reason: SandboxReason
    ) -> str:
        """Nothing was run."""
        try:
            async with self._sessions() as session, session.begin():
                await self._finish(session, run, _all_discarded(tests, reason))
        except _TakenOverError:
            return TAKEN_OVER
        return NO_SOURCE if reason is SandboxReason.NO_SOURCE else NOT_ALLOWED

    async def _store(
        self,
        run: SandboxRun,
        tests: Sequence[TakenTest],
        attempts: Sequence[Attempt],
        executed: Executed,
    ) -> str:
        try:
            # One transaction: no state in which only a part of it is there.
            async with self._sessions() as session, session.begin():
                allowed = await self._may(session, run)
                if not allowed:
                    # Withdrawn meanwhile, or there is a newer commit. Nothing that
                    # quotes the code is stored then.
                    attempts = _all_discarded(tests, SandboxReason.NOT_ALLOWED)
                await self._finish(session, run, attempts)
        except _TakenOverError:
            return TAKEN_OVER
        log.info(
            "sandbox_results_stored",
            review_run_id=run.run_id,
            kept=_count(attempts, SandboxOutcome.KEPT),
            candidates=_count(attempts, SandboxOutcome.REGRESSION_CANDIDATE),
            discarded=_count(attempts, SandboxOutcome.DISCARDED),
            repaired=_count(attempts, SandboxOutcome.REPAIRED),
            files_left_out=executed.files_left_out,
            packages_left_out=executed.packages_left_out,
        )
        return DONE if allowed else NOT_ALLOWED

    async def _finish(
        self, session: AsyncSession, run: SandboxRun, attempts: Sequence[Attempt]
    ) -> None:
        if not await finish_attempts(session, SANDBOX, run.run_id, attempts):
            # An exception, so that nothing of it is committed.
            raise _TakenOverError

    # --- The files -------------------------------------------------------------------

    async def _files(
        self, run: SandboxRun, tests: Sequence[TakenTest], still_allowed: StillAllowed
    ) -> dict[str, str]:
        """The tested files and what they import of their own repository, as far as it
        goes. Not redacted: they stay on this machine, and in the sandbox."""
        if not await still_allowed():
            raise PermissionEndedError
        token = await self._auth.get_installation_token(
            run.github_installation_id, pull_scope(run.github_repository_id)
        )
        found: dict[str, str] = {}
        asked: set[str] = set()

        async def read(path: str) -> str | None:
            if path in found:
                return found[path]
            if (
                path in asked
                or len(asked) >= MAX_READS
                or not is_safe_path(path)
                or is_secret_file(path)
            ):
                return None
            asked.add(path)
            text = await self._pulls.get_file(
                token,
                github_repository_id=run.github_repository_id,
                path=path,
                ref=run.head_sha,
                max_bytes=MAX_FILE_BYTES,
                still_allowed=still_allowed,
            )
            if not isinstance(text, str):
                return None
            found[path] = text
            return text

        requirements = await read(REQUIREMENTS)
        # Packages from elsewhere are not looked for in the repository.
        elsewhere = {
            line.partition("=")[0].partition("[")[0].replace("-", "_")
            for line in read_requirements(requirements or "").lines
        }
        waiting: list[tuple[str, str]] = []
        for path in dict.fromkeys(test.path for test in tests):
            module = module_name(path)
            if module is not None:
                waiting.append((path, import_root(path, module)))
        done: set[tuple[str, str]] = set()
        while waiting:
            path, root = waiting.pop(0)
            if (path, root) in done:
                continue
            done.add((path, root))
            text = await read(path)
            if text is None:
                continue
            # These run as well when the file is imported.
            waiting += [(package, root) for package in _packages_above(path, root)]
            places = await asyncio.to_thread(_imported, path, root, text, elsewhere)
            for choices in places:
                for choice in choices:
                    if await read(choice) is not None:
                        waiting.append((choice, root))
                        break
        if len(asked) >= MAX_READS:
            log.info("sandbox_source_cut", review_run_id=run.run_id, files=len(found))
        return found


async def _nothing(_: int) -> bool:
    """For a runner that only clears away."""
    return False


# --- Which files --------------------------------------------------------------------


def _packages_above(path: str, root: str) -> list[str]:
    """The ``__init__.py`` of every folder between the root and the file."""
    above = path.split("/")[:-1]
    first = len(root.split("/")) if root else 0
    return [
        "/".join([*above[:end], "__init__.py"])
        for end in range(first + 1, len(above) + 1)
    ]


def _imported(
    path: str, root: str, text: str, elsewhere: set[str]
) -> list[tuple[str, ...]]:
    """For each module that is imported: where it can be, the likeliest place first."""
    tree = parse_python(text)
    if tree is None:
        return []
    start = root.split("/") if root else []
    here = path.split("/")[:-1]
    places: dict[tuple[str, ...], None] = {}

    def add(folder: Sequence[str], dotted: Sequence[str]) -> None:
        if dotted:
            base = "/".join([*folder, *dotted])
            places[(f"{base}.py", f"{base}/__init__.py")] = None

    for node in ast.walk(tree):
        folder = start
        if isinstance(node, ast.Import):
            modules = [alias.name.split(".") for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module.split(".") if node.module else []
            # Each name may be a module of its own.
            modules = [base, *([*base, alias.name] for alias in node.names)]
            if node.level:
                up = len(here) - (node.level - 1)
                # Out of the packages: Python refuses that as well.
                modules = modules if up >= len(start) else []
                folder = here[:up]
        else:
            continue
        for module in modules:
            if folder is not start or not _is_elsewhere(module[0], elsewhere):
                add(folder, module)
    return list(places)


def _is_elsewhere(name: str, elsewhere: set[str]) -> bool:
    # `module_name`: None for what Python has itself.
    return name.lower() in elsewhere or module_name(f"{name}.py") is None


# --- The tests again ----------------------------------------------------------------


def _ready(
    tests: Sequence[TakenTest], files: Mapping[str, str]
) -> dict[int, GeneratedTest]:
    """Those that can be run, by the id of the stored test."""
    made = {test.id: _generated(test, files.get(test.path)) for test in tests}
    return {number: test for number, test in made.items() if test is not None}


def _generated(test: TakenTest, text: str | None) -> GeneratedTest | None:
    """What is stored is less than what the sandbox and a repair need. The rest is read
    from the file at the same commit, by the same code as the first time."""
    if text is None or MARK.search(test.code):
        # With a mark where a secret was, it would test something else.
        return None
    target = _target(test, text)
    if target is None:
        return None
    checked = validate(
        test.code,
        module=target.module,
        importable=target.importable,
        tested=target.name.partition(".")[0],
    )
    if isinstance(checked, Rejected):
        return None
    return GeneratedTest(target, file_name(target), test.code, checked.tests)


def _target(test: TakenTest, text: str) -> Target | None:
    line = DiffLine(LineKind.ADDED, None, test.line, "")
    # As if only its first line had been changed: then it is the only one found.
    change = ChangedFile(
        path=test.path,
        previous_path=None,
        status=FileStatus.MODIFIED,
        hunks=(Hunk(test.line, 0, test.line, 1, (line,)),),
    )
    if test.line > len(text.split("\n")):
        return None
    nothing_to_send = FileContext(test.path, "", (), (), frozenset(), {})
    targets = find_targets([PreparedFile(change, text, nothing_to_send)])
    return next((one for one in targets if one.name == test.name), None)


# --- Repairing ----------------------------------------------------------------------


class _Repair:
    """``TestWriter.repair`` with everything around it that must not go wrong."""

    def __init__(
        self, writer: TestWriter, still_allowed: StillAllowed, run_id: int
    ) -> None:
        self._writer = writer
        self._still_allowed = still_allowed
        self._run_id = run_id
        self._is_over = False

    async def __call__(self, test: GeneratedTest, said: str) -> Result:
        if self._is_over or not await self._still_allowed():
            return NotGenerated(test.target, NoTest.NOT_ASKED)
        result = await self._repaired(test, said)
        if isinstance(result, NotGenerated):
            # The next one would most likely end in the same way, and a failure is paid
            # for in full.
            self._is_over = result.reason in (NoTest.NO_ANSWER, NoTest.SIMULATED)
            log.info(
                "sandbox_test_not_repaired",
                review_run_id=self._run_id,
                reason=result.reason.value,
            )
            return result
        redacted = await asyncio.to_thread(redact, result.code)
        if redacted.text != result.code or MARK.search(result.code):
            # It is stored without secrets, and what is stored has to be what ran.
            return NotGenerated(test.target, NoTest.REJECTED)
        return result

    async def _repaired(self, test: GeneratedTest, said: str) -> Result:
        try:
            return await self._writer.repair(test, said)
        except Exception as error:
            problem = type(error).__name__
        log.warning(
            "sandbox_repair_failed", review_run_id=self._run_id, error_type=problem
        )
        return NotGenerated(test.target, NoTest.NO_ANSWER)


# --- What happened ------------------------------------------------------------------


@dataclass(frozen=True)
class _Container:
    ran: Ran
    duration_ms: int


class _WatchedRunner(Runner):
    """Keeps how each container ended and how long it took. And asks GitHub, before the
    first one that holds code of the repository."""

    def __init__(
        self,
        engine: Engine,
        may_execute: MayExecute,
        is_private: Callable[[], Awaitable[bool]],
        **options: float,
    ) -> None:
        super().__init__(engine, may_execute, **options)
        self._is_private = is_private
        self._was_private = False
        self.install: _Container | None = None
        # By the name of the test file: one, and a second one after a repair.
        self.tests: dict[str, list[_Container]] = {}

    async def run(self, spec: ContainerSpec, repository_id: int) -> Ran:
        if spec.network != NETWORK and not self._was_private:
            # Every container but the one that downloads packages. Once is enough: this
            # commit is from when nobody else could read it.
            if await self._is_private() is not True:
                return Ran(End.NOT_ALLOWED)
            self._was_private = True
        started = time.monotonic()
        ran = await super().run(spec, repository_id)
        if ran.end is End.NOT_ALLOWED:
            # There was none, or it was stopped. What it did is nobody's business now.
            return ran
        container = _Container(ran, _since(started))
        name = next(
            (one.removeprefix("/tests/") for one in spec.command if "/tests/" in one),
            None,
        )
        if name is None:
            self.install = container
        else:
            self.tests.setdefault(name, []).append(container)
        return ran


def _attempts(
    tests: Sequence[TakenTest],
    ready: Mapping[int, GeneratedTest],
    executed: Executed,
    runner: _WatchedRunner,
    source_sha256: str,
) -> list[Attempt]:
    judged = dict(zip(ready, executed.results, strict=True))
    found: list[Attempt] = []
    for test in tests:
        if test.id not in judged:
            found.append(_discarded(test, SandboxReason.NOT_RUNNABLE))
            continue
        found += [
            replace(one, source_sha256=source_sha256)
            for one in _attempts_of(ready[test.id], test.id, judged[test.id], runner)
        ]
    return found


def _attempts_of(
    before: GeneratedTest, test_id: int, judged: Judged, runner: _WatchedRunner
) -> list[Attempt]:
    containers = runner.tests.get(before.file_name, [])
    install = runner.install
    first = containers[0] if containers else None
    outcome = SandboxOutcome(judged.verdict.value)
    reason = SandboxReason(judged.reason.value)
    made = Attempt(
        test_id=test_id,
        attempt=1,
        outcome=outcome,
        reason=reason,
        limit_hit=_limit(first or install),
        duration_ms=first.duration_ms if first else None,
        install_ms=install.duration_ms if install else None,
        output=_output(first, before),
    )
    if not judged.test.repaired:
        return [made]
    # It was repaired, so it has run and failed. Why, only its container knows.
    why = judge(first.ran, before.tests)[0] if first else Reason.NOT_REPAIRED
    second = containers[1] if len(containers) > 1 else None
    return [
        replace(made, outcome=SandboxOutcome.REPAIRED, reason=SandboxReason(why.value)),
        Attempt(
            test_id=test_id,
            attempt=2,
            outcome=outcome,
            reason=reason,
            limit_hit=_limit(second),
            duration_ms=second.duration_ms if second else None,
            output=_output(second, judged.test),
            code=judged.test.code,
        ),
    ]


def _limit(container: _Container | None) -> SandboxLimit | None:
    return _LIMITS.get(container.ran.end) if container else None


def _output(container: _Container | None, test: GeneratedTest) -> str | None:
    """What pytest said about the tests that failed: redacted, then cut."""
    if container is None:
        return None
    cases = judge(container.ran, test.tests)[1]
    parts = [_said(case) for case in cases if case.outcome is not Outcome.PASSED]
    return "\n\n".join(parts)[:MAX_OUTPUT] or None


def _said(case: CaseResult) -> str:
    # The name as well: the code under test may have written the report.
    return clean(f"{case.name}\n{case.message}\n{case.text}")


def _all_discarded(tests: Iterable[TakenTest], reason: SandboxReason) -> list[Attempt]:
    return [_discarded(test, reason) for test in tests]


def _discarded(test: TakenTest, reason: SandboxReason) -> Attempt:
    return Attempt(test.id, 1, SandboxOutcome.DISCARDED, reason)


def _count(attempts: Iterable[Attempt], outcome: SandboxOutcome) -> int:
    return sum(one.outcome is outcome for one in attempts)


def _hash_of(files: Mapping[str, str]) -> str:
    """Of every path and every text, so that no two sets of files have the same."""
    digest = hashlib.sha256()
    for path in sorted(files):
        for part in (path, files[path]):
            content = part.encode("utf-8", "replace")
            digest.update(len(content).to_bytes(8, "big") + content)
    return digest.hexdigest()


def _since(started: float) -> int:
    return round((time.monotonic() - started) * 1000)
