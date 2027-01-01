"""A Docker that only pretends, and generated tests for it."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from app.sandbox.engine import EngineError, EngineProblem, Found, Need, Output, State
from app.sandbox.specs import ContainerSpec
from app.testgen.generate import GeneratedTest
from app.testgen.targets import Target


@dataclass(frozen=True)
class Plan:
    """What one container will do."""

    exit_code: int = 0
    stdout: bytes = b""
    stderr: bytes = b""
    out_of_memory: bool = False
    never_ends: bool = False
    # Put into /wheels, like pip does.
    wheels: tuple[str, ...] = ()


@dataclass
class FakeEngine:
    """Each new container takes the next plan."""

    plans: list[Plan] = field(default_factory=list)
    # The name of a question -> what goes wrong there.
    errors: dict[str, EngineProblem] = field(default_factory=dict)
    # What is not there.
    lacks: tuple[Need, ...] = ()
    # What was looked for, each time.
    needed: list[dict[str, str]] = field(default_factory=list)
    # Is waited for before the answer, to cancel somebody at this point.
    pauses: dict[str, Callable[[], Awaitable[None]]] = field(default_factory=dict)
    asked: list[str] = field(default_factory=list)
    specs: list[ContainerSpec] = field(default_factory=list)
    # What is there now.
    containers: dict[str, Plan] = field(default_factory=dict)
    found: list[Found] = field(default_factory=list)
    # The files that the last container could see: target -> names.
    seen: dict[str, set[str]] = field(default_factory=dict)
    texts: dict[str, str] = field(default_factory=dict)

    async def _ask(self, question: str) -> None:
        self.asked.append(question)
        if question in self.pauses:
            await self.pauses[question]()
        await asyncio.sleep(0)
        if question in self.errors:
            raise EngineError(self.errors[question])

    async def missing(
        self, *, image: str, network: str, runtime: str
    ) -> tuple[Need, ...]:
        self.needed.append({"image": image, "network": network, "runtime": runtime})
        await self._ask("missing")
        return self.lacks

    async def create(self, spec: ContainerSpec) -> None:
        self.specs.append(spec)
        self.containers[spec.name] = self.plans.pop(0) if self.plans else Plan()
        for mount in spec.mounts:
            files = [p for p in mount.source.rglob("*") if p.is_file()]
            self.seen[mount.target] = {
                p.relative_to(mount.source).as_posix() for p in files
            }
            if mount.target in ("/src", "/tests"):
                self.texts |= {p.name: p.read_text("utf-8") for p in files}
            elif mount.source.is_file():
                self.texts[mount.target] = mount.source.read_text("utf-8")
            elif not mount.read_only:
                self._fill(mount.source, self.containers[spec.name])
        await self._ask("create")

    def _fill(self, folder: Path, plan: Plan) -> None:
        for name in plan.wheels:
            (folder / name).write_bytes(b"")

    async def start(self, name: str) -> None:
        await self._ask("start")

    async def state(self, name: str) -> State:
        await self._ask("state")
        plan = self.containers[name]
        return State(plan.never_ends, plan.exit_code, plan.out_of_memory)

    async def output(self, name: str, *, max_bytes: int) -> Output:
        await self._ask("output")
        plan = self.containers[name]
        return Output(plan.stdout[-max_bytes:], plan.stderr[-max_bytes:])

    async def remove(self, name: str) -> None:
        await self._ask("remove")
        self.containers.pop(name, None)

    async def find(self, label: str) -> list[Found]:
        await self._ask("find")
        return self.found


def generated(
    number: int = 1,
    *,
    path: str = "shop/prices.py",
    module: str = "shop.prices",
    code: str = "code\n",
    file_name: str | None = None,
) -> GeneratedTest:
    target = Target(path, module, "total", False, 1, "", "", "", ("total",))
    name = file_name or f"test_codesage_total_{number}.py"
    return GeneratedTest(target, name, code, ("test_a", "test_b"))
