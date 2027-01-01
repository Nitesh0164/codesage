"""The real sandbox: does it hold? NOT part of the normal run.

These tests build nothing and pull nothing. They need both images, and they make their
own networks and proxy (``codesage_sandbox_it_...``), which they remove again. In the
root of the repository:

    docker build --tag codesage_sandbox:local sandbox-image
    docker build --tag codesage_egress_proxy:local egress-proxy
    $env:CODESAGE_SANDBOX_TESTS = "1"
    Set-Location backend; uv run pytest tests/test_sandbox_docker.py

``CODESAGE_SANDBOX_RUNTIME=runsc`` runs them with gVisor. That is how they have to pass
before the sandbox is switched on in production.
"""

import ast
import os
import secrets
import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import docker  # type: ignore[import-untyped]
import pytest

from app.sandbox.docker_engine import DockerEngine, connect
from app.sandbox.engine import Need
from app.sandbox.execute import Executed, Job, Reason, Sandbox, Verdict
from app.sandbox.runner import End, Ran, Runner, new_name
from app.sandbox.specs import (
    ContainerSpec,
    SandboxConfig,
    install_spec,
    test_spec,
)
from app.testgen.generate import GeneratedTest, NoTest, NotGenerated
from support.sandbox import generated

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("CODESAGE_SANDBOX_TESTS") != "1",
        reason="needs Docker and two images: see the top of this file",
    ),
]

PROXY_IMAGE = "codesage_egress_proxy:local"


@dataclass(frozen=True)
class Place:
    engine: DockerEngine
    config: SandboxConfig


@pytest.fixture(scope="module")
def place() -> Iterator[Place]:
    client = docker.from_env()
    word = f"codesage_sandbox_it_{secrets.token_hex(4)}"
    made: list[Any] = []
    try:
        # As in docker-compose.yml: one network without a way out, and one with.
        inside = client.networks.create(
            f"{word}_egress",
            internal=True,
            options={"com.docker.network.bridge.gateway_mode_ipv4": "isolated"},
        )
        made.append(inside)
        outside = client.networks.create(f"{word}_out")
        made.append(outside)
        proxy = client.containers.create(
            PROXY_IMAGE,
            name=f"{word}_proxy",
            network=outside.name,
            mem_limit="256m",
            security_opt=["no-new-privileges:true"],
        )
        made.append(proxy)
        inside.connect(proxy)
        proxy.start()
        config = SandboxConfig(
            runtime=os.environ.get("CODESAGE_SANDBOX_RUNTIME", "runc"),
            network=inside.name,
            proxy=f"http://{proxy.name}:3128",
        )
        yield Place(connect(), config)
    finally:
        for one in reversed(made):
            if one in made[:2]:
                one.remove()
            else:
                one.remove(force=True, v=True)
        client.close()


async def yes(repository_id: int) -> bool:
    return True


async def python(place: Place, spec: ContainerSpec, code: str) -> Ran:
    """Our own code, in exactly the container of ``spec``."""
    runner = Runner(place.engine, yes)
    return await runner.run(replace(spec, command=("python", "-I", "-c", code)), 1)


def install(place: Place, tmp_path: Path, requirements: str = "") -> ContainerSpec:
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    wheels.chmod(0o777)
    file = tmp_path / "requirements.txt"
    file.write_text(requirements)
    return install_spec(
        place.config,
        name=new_name("install"),
        run_id=1,
        requirements=file,
        wheels=wheels,
    )


def offline(place: Place, tmp_path: Path) -> ContainerSpec:
    for name in ("source", "tests"):
        (tmp_path / name).mkdir()
    return test_spec(
        place.config,
        name=new_name("test"),
        run_id=1,
        source=tmp_path / "source",
        import_root="",
        tests=tmp_path / "tests",
        test_file="test_codesage_x.py",
        packages=None,
    )


# --- Is everything there? -------------------------------------------------------------


async def test_what_is_missing_is_named(place: Place) -> None:
    config = place.config
    there = {
        "image": config.image,
        "network": config.network,
        "runtime": config.runtime,
    }
    open_network = config.network.removesuffix("_egress") + "_out"
    for change, expected in (
        ({}, ()),
        ({"image": "codesage_sandbox:nothing"}, (Need.IMAGE,)),
        ({"network": "codesage_sandbox_it_nothing"}, (Need.NETWORK,)),
        ({"network": open_network}, (Need.NETWORK_IS_OPEN,)),
        ({"runtime": "nothing"}, (Need.RUNTIME,)),
    ):
        assert await place.engine.missing(**{**there, **change}) == expected, change


# --- The way out ----------------------------------------------------------------------

CONNECT = """
import socket
try:
    socket.create_connection(({host!r}, {port}), timeout=5)
except OSError:
    print("blocked")
else:
    print("OPEN")
"""
THROUGH_PROXY = """
import socket
proxy = socket.create_connection(({proxy!r}, 3128), timeout=10)
proxy.sendall(b"CONNECT {target} HTTP/1.1\\r\\nHost: {target}\\r\\n\\r\\n")
print(proxy.recv(100).split()[1].decode())
"""


@pytest.mark.parametrize(
    ("host", "port"),
    [
        ("1.1.1.1", 443),
        ("pypi.org", 443),
        ("169.254.169.254", 80),
        ("host.docker.internal", 55432),
        ("172.17.0.1", 22),
    ],
)
async def test_there_is_no_direct_way_out(
    place: Place, tmp_path: Path, host: str, port: int
) -> None:
    code = CONNECT.format(host=host, port=port)
    for name, make in (("a", install), ("b", offline)):
        folder = tmp_path / name
        folder.mkdir()
        ran = await python(place, make(place, folder), code)
        assert (ran.end, ran.stdout.strip()) == (End.FINISHED, b"blocked"), name


NEIGHBOURS = """
import ipaddress, socket
own = socket.gethostbyname(socket.gethostname())
proxy = socket.gethostbyname({proxy!r})
print("default route", any(line.split()[1] == "00000000"
      for line in open("/proc/net/route").readlines()[1:]))
there = []
for one in list(ipaddress.ip_network(own + "/28", strict=False).hosts()):
    if str(one) in (own, proxy):
        continue
    try:
        socket.create_connection((str(one), 1), timeout=0.5).close()
        there.append(str(one))
    except ConnectionRefusedError:
        # A no is an answer too: somebody is there.
        there.append(str(one))
    except OSError:
        pass
print("others", there)
"""


async def test_nobody_but_the_proxy_is_in_the_network(
    place: Place, tmp_path: Path
) -> None:
    """Above all not this machine, which has an address in an ordinary network."""
    proxy = place.config.proxy.removeprefix("http://").removesuffix(":3128")
    code = NEIGHBOURS.format(proxy=proxy)
    ran = await python(place, install(place, tmp_path), code)
    said = ran.stdout.decode().splitlines()
    assert said == ["default route False", "others []"], ran.stderr[-500:]


@pytest.mark.parametrize(
    ("target", "status"),
    [
        ("pypi.org:443", b"200"),
        ("files.pythonhosted.org:443", b"200"),
        ("pypi.org:80", b"403"),
        ("test.pypi.org:443", b"403"),
        ("example.com:443", b"403"),
        ("1.1.1.1:443", b"403"),
        ("169.254.169.254:80", b"403"),
        ("169.254.169.254:443", b"403"),
        ("host.docker.internal:443", b"403"),
        ("localhost:3128", b"403"),
    ],
)
async def test_the_proxy_opens_two_names_only(
    place: Place, tmp_path: Path, target: str, status: bytes
) -> None:
    proxy = place.config.proxy.removeprefix("http://").removesuffix(":3128")
    code = THROUGH_PROXY.format(proxy=proxy, target=target)
    ran = await python(place, install(place, tmp_path), code)
    assert ran.stdout.strip() == status


async def test_a_package_is_downloaded(place: Place, tmp_path: Path) -> None:
    spec = install(place, tmp_path, "iniconfig==2.3.1\n")
    ran = await Runner(place.engine, yes).run(spec, 1)
    assert (ran.end, ran.exit_code) == (End.FINISHED, 0), ran.stderr[-500:]
    (wheel,) = (tmp_path / "wheels").iterdir()
    assert wheel.name == "iniconfig-2.3.1-py3-none-any.whl"


# --- The walls ------------------------------------------------------------------------

LOOK = """
import os
status = open("/proc/self/status").read()
def field(name):
    return status.split(name + ":")[1].split()[0]
def can_write(path):
    try:
        open(path + "/x", "w").close()
        return True
    except OSError:
        return False
print(os.getuid(), os.getgid(), int(field("CapEff"), 16), int(field("CapBnd"), 16))
print([p for p in ("/", "/src", "/tests", "/sandbox", "/etc", "/home", "/var/tmp",
                   "/work", "/tmp") if can_write(p)])
print(sorted(set(os.environ) - {"PATH", "HOME", "HOSTNAME", "LANG", "GPG_KEY"}))
print(os.path.exists("/var/run/docker.sock"))
"""


async def test_the_user_has_no_rights_and_writes_only_to_memory(
    place: Place, tmp_path: Path
) -> None:
    ran = await python(place, offline(place, tmp_path), LOOK)
    lines = ran.stdout.decode().splitlines()
    assert lines[0] == "10001 10001 0 0", ran.stderr[-500:]
    assert lines[1] == "['/work', '/tmp']"
    assert lines[3] == "False"
    names = ast.literal_eval(lines[2])
    assert all(name.startswith(("PYTHON", "PIP_")) for name in names)


async def test_an_endless_loop_is_ended(place: Place, tmp_path: Path) -> None:
    spec = replace(offline(place, tmp_path), seconds=5.0)
    assert (await python(place, spec, "while True: pass")).end is End.TIMED_OUT


async def test_a_no_ends_a_container_that_is_running(
    place: Place, tmp_path: Path
) -> None:
    asked = 0

    async def once(repository_id: int) -> bool:
        nonlocal asked
        asked += 1
        return asked == 1

    spec = replace(
        offline(place, tmp_path), command=("python", "-c", "while True: pass")
    )
    began = time.monotonic()
    ran = await Runner(place.engine, once).run(spec, 1)
    assert ran.end is End.NOT_ALLOWED
    assert time.monotonic() - began < 30
    found = await place.engine.find("codesage.sandbox=true")
    assert spec.name not in [name for one in found for name in one.names]


async def test_a_fork_bomb_stays_inside(place: Place, tmp_path: Path) -> None:
    code = """
import os, time
made = 0
try:
    while made < 1000:
        if os.fork() == 0:
            time.sleep(60)
            os._exit(0)
        made += 1
except OSError:
    print("limit", made < 128, flush=True)
os._exit(0)
"""
    ran = await python(place, offline(place, tmp_path), code)
    assert ran.stdout.strip() == b"limit True"


@pytest.mark.parametrize(
    "code",
    [
        "x = bytearray(2_000_000_000); print(len(x))",
        # A file in /work counts as well: it is in memory. Not ``bytes(n)``, which is
        # only promised and uses nothing until somebody writes to it.
        "open('/work/a', 'wb').write(b'x' * 250_000_000); b = b'x' * 400_000_000",
    ],
)
async def test_memory_has_an_end(place: Place, tmp_path: Path, code: str) -> None:
    ran = await python(place, offline(place, tmp_path), code)
    assert ran.end is End.OUT_OF_MEMORY or ran.exit_code != 0


async def test_what_it_prints_does_not_fill_the_disk(
    place: Place, tmp_path: Path
) -> None:
    code = "for _ in range(50): print('x' * 1_000_000, end='')\nprint('end')"
    ran = await python(place, offline(place, tmp_path), code)
    assert ran.stdout.endswith(b"xend\n")
    assert len(ran.stdout) <= 300_000


async def test_nothing_is_left_behind(place: Place, tmp_path: Path) -> None:
    spec = offline(place, tmp_path)
    await python(place, spec, "pass")
    names = [
        name
        for found in await place.engine.find("codesage.sandbox=true")
        for name in found.names
    ]
    assert spec.name not in names


# --- All of it ------------------------------------------------------------------------


async def declined(test: GeneratedTest, said: str) -> GeneratedTest | NotGenerated:
    return NotGenerated(test.target, NoTest.DECLINED)


@pytest.mark.parametrize(
    ("expected", "verdict"),
    [(2, Verdict.KEPT), (3, Verdict.REGRESSION_CANDIDATE)],
)
async def test_a_test_with_a_package_from_pypi(
    place: Place, tmp_path: Path, expected: int, verdict: Verdict
) -> None:
    code = (
        "from shop.prices import total\n\n\n"
        "def test_a():\n    assert total('a b') == 2\n\n\n"
        f"def test_b():\n    assert total('a b') == {expected}\n"
    )
    source = (
        "import toolz\n\n\ndef total(text):\n"
        "    assert toolz.__file__.startswith('/work/site')\n"
        "    return len(text.split())\n"
    )
    done: Executed = await Sandbox(
        Runner(place.engine, yes), place.config, tmp_path
    ).execute(
        Job(
            repository_id=1,
            run_id=1,
            files={"src/shop/prices.py": source},
            requirements="toolz==1.0.0\n",
            tests=(generated(path="src/shop/prices.py", code=code),),
        ),
        declined,
    )
    (one,) = done.results
    assert one.verdict is verdict, one.evidence
    assert one.reason in (Reason.PASSED, Reason.EXPECTATION_NOT_MET)
