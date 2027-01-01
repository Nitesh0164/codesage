"""What is really asked of Docker. Its SDK is installed, but no Docker is asked."""

from dataclasses import fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests
from docker.errors import (  # type: ignore[import-untyped]
    APIError,
    ImageNotFound,
    NotFound,
)
from docker.models.containers import (  # type: ignore[import-untyped]
    _create_container_args,
)

from app.sandbox.docker_engine import DockerEngine, create_arguments
from app.sandbox.engine import EngineError, EngineProblem, Need, Output, State
from app.sandbox.specs import ContainerSpec, Mount, SandboxConfig, install_spec

MB = 1024 * 1024
SPEC = install_spec(
    SandboxConfig(runtime="runsc"),
    name="codesage_sandbox_install_1",
    run_id=7,
    requirements=Path("/w/requirements.txt"),
    wheels=Path("/w/wheels"),
)


def sent(spec: ContainerSpec) -> tuple[dict[str, Any], dict[str, Any]]:
    """As the SDK would send it. It refuses a word it does not know."""
    arguments = create_arguments(spec) | {"version": "1.47"}
    created = _create_container_args(arguments)
    return created, created.pop("host_config")


def test_every_rule_reaches_docker() -> None:
    created, host = sent(SPEC)
    assert created == {
        "image": "codesage_sandbox:local",
        "command": list(SPEC.command),
        "name": SPEC.name,
        "environment": {"HOME": "/tmp"},  # noqa: S108
        "use_config_proxy": False,
        "labels": SPEC.labels,
        "user": "10001:10001",
        "stdin_open": False,
        "tty": False,
        "detach": True,
    }
    assert host.pop("Ulimits") == [
        {"Name": "core", "Soft": 0, "Hard": 0},
        {"Name": "nofile", "Soft": 1024, "Hard": 1024},
        {"Name": "fsize", "Soft": 300 * MB, "Hard": 300 * MB},
    ]
    assert [dict(mount) for mount in host.pop("Mounts")] == [
        {
            "Target": mount.target,
            "Source": str(mount.source),
            "Type": "bind",
            "ReadOnly": mount.read_only,
        }
        for mount in SPEC.mounts
    ]
    assert host == {
        "NetworkMode": "codesage_sandbox_egress",
        "Runtime": "runsc",
        "ReadonlyRootfs": True,
        "Tmpfs": SPEC.tmpfs,
        "Memory": 512 * MB,
        "MemorySwap": 512 * MB,
        "NanoCpus": 1_000_000_000,
        "PidsLimit": 128,
        "CapDrop": ["ALL"],
        "SecurityOpt": ["no-new-privileges:true"],
        "IpcMode": "private",
        "Init": True,
        "LogConfig": {
            "Type": "json-file",
            "Config": {"max-size": str(MB), "max-file": "2"},
        },
    }


def test_no_field_of_a_spec_is_forgotten() -> None:
    """Each field is changed once, and something else has to be sent."""
    other: dict[str, Any] = {
        "mounts": (Mount(Path("/y"), "/y"),),
        "tmpfs": {},
        "labels": {},
        "environment": {},
        "ulimits": {},
        "command": ("x",),
        "cap_drop": (),
        "security_opt": (),
        "read_only_root": False,
    }
    for field in fields(ContainerSpec):
        if field.name == "seconds":
            # Not for Docker: the runner looks at the clock.
            continue
        value = getattr(SPEC, field.name)
        new = other.get(
            field.name, value + 1_000_000 if isinstance(value, int) else "other"
        )
        assert sent(replace(SPEC, **{field.name: new})) != sent(SPEC), field.name


def engine() -> tuple[DockerEngine, MagicMock]:
    client = MagicMock()
    return DockerEngine(client), client


async def test_create_does_not_start_or_pull() -> None:
    asked, client = engine()
    await asked.create(SPEC)
    assert [call[0] for call in client.mock_calls] == ["containers.create"]
    assert client.containers.create.call_args.kwargs["name"] == SPEC.name


ALL = {"image": "i", "network": "n", "runtime": "runsc"}


def complete(client: MagicMock) -> None:
    client.api.inspect_network.return_value = {"Name": "n", "Internal": True}
    client.api.info.return_value = {"Runtimes": {"runc": {}, "runsc": {}}}


async def test_nothing_is_missing_and_nothing_is_made() -> None:
    asked, client = engine()
    complete(client)
    assert await asked.missing(**ALL) == ()
    assert [str(call) for call in client.mock_calls] == [
        "call.api.inspect_image('i')",
        "call.api.inspect_network('n')",
        "call.api.info()",
    ]


@pytest.mark.parametrize(
    ("question", "answer", "needs"),
    [
        ("inspect_image", ImageNotFound("x"), (Need.IMAGE,)),
        ("inspect_network", NotFound("x"), (Need.NETWORK,)),
        ("inspect_network", {"Name": "other", "Internal": True}, (Need.NETWORK,)),
        ("inspect_network", {"Name": "n", "Internal": False}, (Need.NETWORK_IS_OPEN,)),
        ("inspect_network", {"Name": "n", "Internal": "x"}, (Need.NETWORK_IS_OPEN,)),
        ("info", {"Runtimes": {"runc": {}}}, (Need.RUNTIME,)),
    ],
)
async def test_what_is_missing(
    question: str, answer: Any, needs: tuple[Need, ...]
) -> None:
    asked, client = engine()
    complete(client)
    getattr(client.api, question).side_effect = [answer]
    assert await asked.missing(**ALL) == needs


async def test_everything_that_is_missing_is_named() -> None:
    asked, client = engine()
    client.api.inspect_image.side_effect = ImageNotFound("x")
    client.api.inspect_network.side_effect = NotFound("x")
    client.api.info.return_value = {"Runtimes": {}}
    assert await asked.missing(**ALL) == (Need.IMAGE, Need.NETWORK, Need.RUNTIME)


@pytest.mark.parametrize(
    ("question", "answer", "problem"),
    [
        ("inspect_image", APIError("quoted"), EngineProblem.REFUSED),
        ("inspect_network", {"Name": "n"}, EngineProblem.REFUSED),
        ("info", {}, EngineProblem.REFUSED),
        ("info", requests.ConnectionError("quoted"), EngineProblem.UNREACHABLE),
    ],
)
async def test_an_answer_that_does_not_say_it_is_an_error(
    question: str, answer: Any, problem: EngineProblem
) -> None:
    asked, client = engine()
    complete(client)
    getattr(client.api, question).side_effect = [answer]
    with pytest.raises(EngineError) as caught:
        await asked.missing(**ALL)
    assert caught.value.problem is problem


async def test_start() -> None:
    asked, client = engine()
    await asked.start("x")
    client.containers.get.assert_called_once_with("x")
    client.containers.get.return_value.start.assert_called_once_with()


@pytest.mark.parametrize(
    ("status", "is_running"),
    [("created", True), ("running", True), ("exited", False), ("dead", False)],
)
async def test_state(status: str, is_running: bool) -> None:
    asked, client = engine()
    state = {"Status": status, "ExitCode": 3, "OOMKilled": True}
    client.containers.get.return_value.attrs = {"State": state}
    assert await asked.state("x") == State(is_running, 3, True)


async def test_only_the_end_of_the_output_is_kept() -> None:
    asked, client = engine()

    def logs(*, stdout: bool, stderr: bool, stream: bool, follow: bool) -> Any:
        assert (stream, follow) == (True, False)
        assert stdout is not stderr
        return iter([b"12345", b"678", b"9"] if stdout else [b"err"])

    client.containers.get.return_value.logs = logs
    assert await asked.output("x", max_bytes=4) == Output(b"6789", b"err")


async def test_remove_also_ends_it_and_does_not_mind_if_it_is_gone() -> None:
    asked, client = engine()
    await asked.remove("x")
    client.api.remove_container.assert_called_once_with("x", v=True, force=True)
    client.api.remove_container.side_effect = NotFound("gone")
    await asked.remove("x")


async def test_find() -> None:
    asked, client = engine()
    client.api.containers.return_value = [
        {"Id": "1", "Names": ["/a", "/b"], "Labels": {"k": "v"}, "Created": 0},
        {"Id": "2", "Names": None, "Labels": None, "Created": 60},
    ]
    first, second = await asked.find("k=v")
    client.api.containers.assert_called_once_with(all=True, filters={"label": "k=v"})
    assert (first.id, first.names, first.labels) == ("1", ("a", "b"), {"k": "v"})
    assert first.created_at == datetime(1970, 1, 1, tzinfo=UTC)
    assert (second.names, second.labels) == ((), {})


@pytest.mark.parametrize(
    ("error", "problem"),
    [
        (ImageNotFound("quoted"), EngineProblem.NO_IMAGE),
        (NotFound("quoted"), EngineProblem.NOT_FOUND),
        (APIError("quoted"), EngineProblem.REFUSED),
        (requests.ConnectionError("quoted"), EngineProblem.UNREACHABLE),
        (requests.ReadTimeout("quoted"), EngineProblem.UNREACHABLE),
        (KeyError("quoted"), EngineProblem.REFUSED),
    ],
)
async def test_an_error_says_what_and_quotes_nothing(
    error: Exception, problem: EngineProblem
) -> None:
    asked, client = engine()
    client.containers.create.side_effect = error
    with pytest.raises(EngineError) as caught:
        await asked.create(SPEC)
    assert caught.value.problem is problem
    assert "quoted" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
