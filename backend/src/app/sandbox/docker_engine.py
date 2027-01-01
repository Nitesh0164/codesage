"""The sandbox's questions to the real Docker. The only file that uses its SDK.

The SDK waits while it asks, so every question runs in a thread.

Two habits of the SDK are turned off: it would put the proxy settings of this user
(maybe with a password) into every container, and ``run`` would pull an image that is
missing. Here ``create`` is used, which does not.
"""

import asyncio
import contextlib
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, TypeVar

import docker  # type: ignore[import-untyped]
import requests
from docker.errors import (  # type: ignore[import-untyped]
    DockerException,
    ImageNotFound,
    NotFound,
)
from docker.types import (  # type: ignore[import-untyped]
    LogConfig,
    Ulimit,
)
from docker.types import Mount as DockerMount

from app.sandbox.engine import (
    EngineError,
    EngineProblem,
    Found,
    Need,
    Output,
    State,
)
from app.sandbox.specs import ContainerSpec

# For one answer of Docker.
TIMEOUT_SECONDS = 30
_ENDED = frozenset({"exited", "dead"})

_T = TypeVar("_T")


def connect() -> "DockerEngine":  # pragma: no cover  (asks Docker at once)
    try:
        return DockerEngine(docker.from_env(timeout=TIMEOUT_SECONDS))
    except (DockerException, requests.RequestException):
        raise EngineError(EngineProblem.UNREACHABLE) from None


def create_arguments(spec: ContainerSpec) -> dict[str, Any]:
    """Every field of the spec in the words of the SDK."""
    return {
        "image": spec.image,
        "command": list(spec.command),
        "name": spec.name,
        "environment": dict(spec.environment),
        "use_config_proxy": False,
        "labels": dict(spec.labels),
        "user": spec.user,
        # "none", or exactly this one network.
        "network_mode": spec.network,
        "runtime": spec.runtime,
        "read_only": spec.read_only_root,
        # `type="bind"`: a folder that does not exist is an error. The older way
        # (`volumes`) would make one.
        "mounts": [
            DockerMount(
                mount.target, str(mount.source), type="bind", read_only=mount.read_only
            )
            for mount in spec.mounts
        ],
        "tmpfs": dict(spec.tmpfs),
        "mem_limit": spec.memory_bytes,
        "memswap_limit": spec.memory_and_swap_bytes,
        "nano_cpus": spec.nano_cpus,
        "pids_limit": spec.pids,
        "cap_drop": list(spec.cap_drop),
        "security_opt": list(spec.security_opt),
        "ulimits": [
            Ulimit(name=name, soft=limit, hard=limit)
            for name, limit in spec.ulimits.items()
        ],
        "log_config": LogConfig(
            type="json-file",
            config={
                "max-size": str(spec.log_bytes),
                "max-file": str(spec.log_files),
            },
        ),
        "privileged": False,
        "ipc_mode": "private",
        # A small first process that clears away the others when it ends.
        "init": True,
        "stdin_open": False,
        "tty": False,
        "detach": True,
    }


class DockerEngine:
    def __init__(self, client: Any) -> None:
        self._client = client

    async def missing(
        self, *, image: str, network: str, runtime: str
    ) -> tuple[Need, ...]:
        def read() -> tuple[Need, ...]:
            needs: list[Need] = []
            try:
                self._client.api.inspect_image(image)
            except ImageNotFound:
                needs.append(Need.IMAGE)
            try:
                found = self._client.api.inspect_network(network)
            except NotFound:
                needs.append(Need.NETWORK)
            else:
                # Docker also finds it by a part of its id.
                if found["Name"] != network:
                    needs.append(Need.NETWORK)
                elif found["Internal"] is not True:
                    needs.append(Need.NETWORK_IS_OPEN)
            if runtime not in self._client.api.info()["Runtimes"]:
                needs.append(Need.RUNTIME)
            return tuple(needs)

        return await _ask(read)

    async def create(self, spec: ContainerSpec) -> None:
        arguments = create_arguments(spec)
        await _ask(lambda: self._client.containers.create(**arguments))

    async def start(self, name: str) -> None:
        await _ask(lambda: self._client.containers.get(name).start())

    async def state(self, name: str) -> State:
        def read() -> State:
            state = self._client.containers.get(name).attrs["State"]
            return State(
                is_running=state["Status"] not in _ENDED,
                exit_code=int(state["ExitCode"]),
                out_of_memory=state["OOMKilled"] is True,
            )

        return await _ask(read)

    async def output(self, name: str, *, max_bytes: int) -> Output:
        def read() -> Output:
            container = self._client.containers.get(name)

            def end_of(stdout: bool) -> bytes:
                kept = bytearray()
                # Docker keeps no more than `log_bytes * log_files`, so this ends.
                for chunk in container.logs(
                    stdout=stdout, stderr=not stdout, stream=True, follow=False
                ):
                    kept += chunk
                    del kept[:-max_bytes]
                return bytes(kept)

            return Output(end_of(True), end_of(False))

        return await _ask(read)

    async def remove(self, name: str) -> None:
        def remove() -> None:
            with contextlib.suppress(NotFound):
                # Not `get` first: it would ask twice, and the force ends it as well.
                self._client.api.remove_container(name, v=True, force=True)

        await _ask(remove)

    async def find(self, label: str) -> list[Found]:
        def read() -> list[Found]:
            listed = self._client.api.containers(all=True, filters={"label": label})
            return [
                Found(
                    id=str(one["Id"]),
                    names=tuple(name.removeprefix("/") for name in one["Names"] or ()),
                    labels=dict(one["Labels"] or {}),
                    created_at=datetime.fromtimestamp(one["Created"], UTC),
                )
                for one in listed
            ]

        return await _ask(read)


async def _ask(question: Callable[[], _T]) -> _T:
    try:
        return await asyncio.to_thread(question)
    except ImageNotFound:
        problem = EngineProblem.NO_IMAGE
    except NotFound:
        problem = EngineProblem.NOT_FOUND
    except DockerException:
        # Before the next one: an answer with an error is both of them.
        problem = EngineProblem.REFUSED
    except requests.RequestException:
        problem = EngineProblem.UNREACHABLE
    except (KeyError, TypeError, ValueError):
        # An answer that is not as we know it.
        problem = EngineProblem.REFUSED
    # Not inside an `except`: that error quotes the command.
    raise EngineError(problem)
