"""One container from its beginning to its end.

    may it run?  ->  create  ->  start  ->  wait, not for ever  ->  read  ->  remove

**It is always removed**, also if the job is cancelled at any of these points. The name
is chosen here before anything is asked, so even a container of which Docker never told
us that it exists can be removed. What survives a crash of this process is found by
``sweep``: by its label AND its name, and only when it is too old to be in use.

**The question whether it may run is asked for every single container**, right before it
is made, and again every few seconds while it runs. An approval can be taken back at any
moment. Then the container is stopped and removed at once, and what it has said is not
even read.
"""

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, TypeVar

import structlog

from app.sandbox.engine import Engine, EngineError, EngineProblem
from app.sandbox.specs import (
    INSTALL_SECONDS,
    LABEL,
    NAME_PREFIX,
    TEST_SECONDS,
    ContainerSpec,
)

log = structlog.get_logger(__name__)

# For a repository: approved, the sandbox is on, and it is private. Only a plain True
# counts as a yes.
MayExecute = Callable[[int], Awaitable[bool]]

MAX_OUTPUT_BYTES = 300_000
POLL_SECONDS = 0.3
# While a container runs: how often it is asked whether it still may, and how long an
# answer may take. None in time is a no.
ASK_AGAIN_SECONDS = 5.0
ANSWER_SECONDS = 10.0
REMOVE_ATTEMPTS = 3
# Every container is over long before that.
LEFTOVER_AGE = timedelta(seconds=5 * (INSTALL_SECONDS + TEST_SECONDS))

_T = TypeVar("_T")


class End(StrEnum):
    # It ended by itself. The exit code says how.
    FINISHED = "finished"
    TIMED_OUT = "timed_out"
    OUT_OF_MEMORY = "out_of_memory"
    NOT_ALLOWED = "not_allowed"
    # Docker did not do what was asked. Says nothing about the code.
    ENGINE_FAILED = "engine_failed"


@dataclass(frozen=True)
class Ran:
    end: End
    exit_code: int | None = None
    stdout: bytes = field(default=b"", repr=False)
    stderr: bytes = field(default=b"", repr=False)
    problem: EngineProblem | None = None


def new_name(step: str) -> str:
    """Random, so that two workers never mean the same one."""
    return f"{NAME_PREFIX}{step}_{secrets.token_hex(8)}"


class Runner:
    def __init__(
        self,
        engine: Engine,
        may_execute: MayExecute,
        *,
        poll_seconds: float = POLL_SECONDS,
    ) -> None:
        self._engine = engine
        self._may_execute = may_execute
        self._poll_seconds = poll_seconds

    async def run(self, spec: ContainerSpec, repository_id: int) -> Ran:
        if await self._may_execute(repository_id) is not True:
            log.info("sandbox_not_allowed", repository_id=repository_id)
            return Ran(End.NOT_ALLOWED)
        try:
            # Not to be cut off: a container that is just being made must be known to
            # be there before it is removed.
            await _to_the_end(self._engine.create(spec))
            await _to_the_end(self._engine.start(spec.name))
            ran = await self._watch(spec, repository_id)
        except EngineError as error:
            ran = Ran(End.ENGINE_FAILED, problem=error.problem)
        finally:
            await _to_the_end(self._remove(spec.name))
        log.info(
            "sandbox_ran",
            container=spec.name,
            repository_id=repository_id,
            end=ran.end.value,
            exit_code=ran.exit_code,
            problem=ran.problem,
        )
        return ran

    async def _watch(self, spec: ContainerSpec, repository_id: int) -> Ran:
        asked = time.monotonic()
        try:
            async with asyncio.timeout(spec.seconds):
                while (state := await self._engine.state(spec.name)).is_running:
                    if time.monotonic() - asked >= ASK_AGAIN_SECONDS:
                        if not await self._still_may(repository_id):
                            # It is ended together with being removed.
                            return Ran(End.NOT_ALLOWED)
                        asked = time.monotonic()
                    await asyncio.sleep(self._poll_seconds)
        except TimeoutError:
            # It is ended together with being removed.
            return Ran(End.TIMED_OUT)
        if state.out_of_memory and state.exit_code != 0:
            return Ran(End.OUT_OF_MEMORY, state.exit_code)
        output = await self._engine.output(spec.name, max_bytes=MAX_OUTPUT_BYTES)
        return Ran(End.FINISHED, state.exit_code, output.stdout, output.stderr)

    async def _still_may(self, repository_id: int) -> bool:
        """No error gets out: if nobody can say, that is a no."""
        try:
            async with asyncio.timeout(ANSWER_SECONDS):
                return await self._may_execute(repository_id) is True
        except Exception as error:
            problem = type(error).__name__
        log.warning(
            "sandbox_permission_unknown",
            repository_id=repository_id,
            error_type=problem,
        )
        return False

    async def _remove(self, name: str) -> None:
        for _ in range(REMOVE_ATTEMPTS):
            try:
                await self._engine.remove(name)
                return
            except EngineError as error:
                problem = error.problem
        # It stays within its limits, and the sweep comes for it.
        log.error("sandbox_not_removed", container=name, problem=problem.value)

    async def sweep(self, *, now: datetime | None = None) -> int:
        """Containers that a crash left behind. How many were removed."""
        limit = (now or datetime.now(UTC)) - LEFTOVER_AGE
        removed = 0
        for found in await self._engine.find(f"{LABEL}=true"):
            # Docker has filtered already. But what is removed here must be ours.
            is_ours = found.labels.get(LABEL) == "true" and any(
                name.startswith(NAME_PREFIX) for name in found.names
            )
            if is_ours and found.created_at < limit:
                try:
                    await self._engine.remove(found.id)
                    removed += 1
                except EngineError as error:
                    log.error("sandbox_not_swept", problem=error.problem.value)
        return removed


async def _to_the_end(work: Coroutine[Any, Any, _T]) -> _T:
    """Also if whoever waits for it is cancelled. That is passed on afterwards."""
    task = asyncio.ensure_future(work)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            # Gives back no error of the task: that one is raised below.
            await asyncio.wait([task])
        except asyncio.CancelledError as error:
            cancelled = error
    if cancelled is not None:
        # So that nobody complains about an error that was never looked at.
        task.exception()
        raise cancelled
    return task.result()
