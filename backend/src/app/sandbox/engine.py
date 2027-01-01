"""What the sandbox asks of Docker. Seven questions, and a fake can answer
them."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from app.sandbox.specs import ContainerSpec


class EngineProblem(StrEnum):
    # No answer from Docker at all.
    UNREACHABLE = "unreachable"
    # It is never pulled from here.
    NO_IMAGE = "no_image"
    NOT_FOUND = "not_found"
    # Everything else, for example a runtime or a network that is not there.
    REFUSED = "refused"


class Need(StrEnum):
    """What has to be there before anything can run. Only the way to the proxy is not
    asked for: a run without packages does not need it."""

    IMAGE = "image"
    NETWORK = "network"
    # It is there, and has a way out to the world.
    NETWORK_IS_OPEN = "network_is_open"
    RUNTIME = "runtime"


class EngineError(Exception):
    """Carries one of our words. What Docker says may quote paths and commands."""

    def __init__(self, problem: EngineProblem) -> None:
        super().__init__(problem.value)
        self.problem = problem


@dataclass(frozen=True)
class State:
    is_running: bool
    exit_code: int
    out_of_memory: bool


@dataclass(frozen=True)
class Output:
    """The end of each one. Written by a stranger."""

    stdout: bytes = field(repr=False)
    stderr: bytes = field(repr=False)


@dataclass(frozen=True)
class Found:
    """A container, as the list of Docker shows it."""

    id: str
    names: tuple[str, ...]
    labels: dict[str, str]
    created_at: datetime


class Engine(Protocol):
    """Every one of these raises ``EngineError`` and nothing else, and ends by itself
    after a while."""

    async def missing(
        self, *, image: str, network: str, runtime: str
    ) -> tuple[Need, ...]:
        """Empty: all of it is there. Only looks, makes nothing."""
        ...

    async def create(self, spec: ContainerSpec) -> None: ...

    async def start(self, name: str) -> None: ...

    async def state(self, name: str) -> State: ...

    async def output(self, name: str, *, max_bytes: int) -> Output:
        """Of a container that has ended."""
        ...

    async def remove(self, name: str) -> None:
        """Also while it is running. No error if there is none."""
        ...

    async def find(self, label: str) -> list[Found]:
        """Also those that have ended."""
        ...
