"""How the two containers are started. Nothing but data, so a test can hold every
field against the rules (CLAUDE.md, "Sandbox rules").

What a repository decides is only: the files in the folders, and the name of the folder
to import from. Everything else is written here.
"""

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from app.core.config import Environment

# Both for a person who looks at `docker ps` and for the sweep.
NAME_PREFIX = "codesage_sandbox_"
LABEL = "codesage.sandbox"
RUN_LABEL = "codesage.sandbox.run"

# Made by docker-compose.yml. The proxy by its address (fixed there, a test compares
# them) and not by its name: the DNS server of Docker, which would know the name, cannot
# be counted on under gVisor. Nothing in there needs another name: the proxy looks up
# the two that are allowed.
NETWORK = "codesage_sandbox_egress"
PROXY = "http://172.30.240.2:3128"

USER = "10001:10001"
MEMORY_BYTES = 512 * 1024 * 1024
ONE_CPU = 1_000_000_000
PIDS = 128
INSTALL_SECONDS = 120.0
TEST_SECONDS = 60.0

_MB = 1024 * 1024
# What a container writes counts as its memory: tmpfs has no disk.
_PRIVATE = "rw,nosuid,nodev,mode=1777"


@dataclass(frozen=True)
class Mount:
    source: Path
    target: str
    read_only: bool = True


@dataclass(frozen=True)
class ContainerSpec:
    """Without defaults where a wrong one would matter."""

    name: str
    image: str
    command: tuple[str, ...]
    # "none", or the one network it is in.
    network: str
    runtime: str
    mounts: tuple[Mount, ...]
    # Folder -> options of the mount.
    tmpfs: dict[str, str]
    seconds: float
    labels: dict[str, str]
    # No secret ever: whoever may use Docker can read it.
    environment: dict[str, str] = field(default_factory=lambda: {"HOME": "/tmp"})  # noqa: S108
    user: str = USER
    read_only_root: bool = True
    memory_bytes: int = MEMORY_BYTES
    # Together with the swap. The same number: there is no swap.
    memory_and_swap_bytes: int = MEMORY_BYTES
    nano_cpus: int = ONE_CPU
    pids: int = PIDS
    cap_drop: tuple[str, ...] = ("ALL",)
    security_opt: tuple[str, ...] = ("no-new-privileges:true",)
    # Each of them soft and hard. fsize: the largest single file.
    ulimits: dict[str, int] = field(
        default_factory=lambda: {"core": 0, "nofile": 1024, "fsize": 300 * _MB}
    )
    # What it prints goes to the disk of this machine. Older parts are thrown away.
    log_bytes: int = 1 * _MB
    log_files: int = 2


@dataclass(frozen=True)
class SandboxConfig:
    runtime: str
    image: str = "codesage_sandbox:local"
    network: str = NETWORK
    proxy: str = PROXY


def runtime_for(environment: Environment) -> str:
    """gVisor in production, without an exception. If it is not installed there, no
    container starts."""
    return "runsc" if environment is Environment.PRODUCTION else "runc"


def install_spec(
    config: SandboxConfig,
    *,
    name: str,
    run_id: int,
    requirements: Path,
    wheels: Path,
) -> ContainerSpec:
    """Downloads packages. Has a way to the proxy, and no code of the repository."""
    return ContainerSpec(
        name=name,
        image=config.image,
        command=(
            # -I: nothing from the environment or the current folder is imported.
            *("python", "-I", "-m", "pip", "download", "--isolated", "--no-input"),
            # No setup.py ever runs: a package without a wheel is an error.
            "--only-binary=:all:",
            *("--index-url", "https://pypi.org/simple", "--proxy", config.proxy),
            *("--no-cache-dir", "--disable-pip-version-check", "--progress-bar=off"),
            *("--retries=1", "--timeout=15", "--quiet"),
            *("--dest", "/wheels", "--requirement", "/in/requirements.txt"),
        ),
        network=config.network,
        runtime=config.runtime,
        mounts=(
            Mount(requirements, "/in/requirements.txt"),
            Mount(wheels, "/wheels", read_only=False),
        ),
        # pip collects everything here before it goes to /wheels, so this is also the
        # limit for all packages together.
        tmpfs={"/tmp": f"{_PRIVATE},noexec,size={300 * _MB}"},  # noqa: S108
        seconds=INSTALL_SECONDS,
        labels={LABEL: "true", RUN_LABEL: str(run_id)},
    )


def test_spec(
    config: SandboxConfig,
    *,
    name: str,
    run_id: int,
    source: Path,
    import_root: str,
    tests: Path,
    test_file: str,
    packages: tuple[Path, Path] | None,
) -> ContainerSpec:
    """Runs one test file. ``import_root``: the folder in the repository in which the
    packages are ("" is the repository itself). ``packages``: the requirements and the
    folder with the wheels."""
    mounts = [Mount(source, "/src"), Mount(tests, "/tests")]
    command = [
        *("python", "-I", "/sandbox/run_tests.py"),
        str(PurePosixPath("/src", import_root)),
        f"/tests/{test_file}",
    ]
    if packages is not None:
        requirements, wheels = packages
        mounts += [
            Mount(requirements, "/in/requirements.txt"),
            Mount(wheels, "/wheels"),
        ]
        command.append("--packages")
    return ContainerSpec(
        name=name,
        image=config.image,
        command=tuple(command),
        network="none",
        runtime=config.runtime,
        mounts=tuple(mounts),
        tmpfs={
            # Not noexec: a package with compiled parts could not be loaded.
            "/work": f"{_PRIVATE},size={320 * _MB}",
            "/tmp": f"{_PRIVATE},noexec,size={64 * _MB}",  # noqa: S108
        },
        seconds=TEST_SECONDS,
        labels={LABEL: "true", RUN_LABEL: str(run_id)},
    )


# pytest would take it for a test.
test_spec.__test__ = False  # type: ignore[attr-defined]


def import_root(path: str, module: str) -> str:
    """Where ``import module`` works for the file ``path``: the other direction of
    ``testgen.targets.module_name``."""
    parts = path.removesuffix(".py").removesuffix("/__init__").split("/")
    names = module.split(".")
    if parts[-len(names) :] != names:
        raise ValueError("the module is not in this file")
    return "/".join(parts[: -len(names)])
