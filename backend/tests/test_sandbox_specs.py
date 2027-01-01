"""Every flag of the two containers against the rules in CLAUDE.md. A field that is new
has to be added here, otherwise the first test fails."""

from dataclasses import asdict
from pathlib import Path

import pytest

from app.core.config import Environment
from app.sandbox.specs import (
    ContainerSpec,
    Mount,
    SandboxConfig,
    import_root,
    install_spec,
    runtime_for,
    test_spec,
)
from app.testgen.targets import module_name

MB = 1024 * 1024
CONFIG = SandboxConfig(runtime="runsc")
WORK = Path("/work-root/x")


def install() -> ContainerSpec:
    return install_spec(
        CONFIG,
        name="codesage_sandbox_install_1",
        run_id=7,
        requirements=WORK / "input" / "requirements.txt",
        wheels=WORK / "wheels",
    )


def run_test(*, packages: bool = True, root: str = "backend/src") -> ContainerSpec:
    return test_spec(
        CONFIG,
        name="codesage_sandbox_test_1",
        run_id=7,
        source=WORK / "source",
        import_root=root,
        tests=WORK / "tests" / "1",
        test_file="test_codesage_x.py",
        packages=(WORK / "input" / "requirements.txt", WORK / "wheels")
        if packages
        else None,
    )


SHARED = {
    "image": "codesage_sandbox:local",
    "runtime": "runsc",
    # No secret, no token, no proxy.
    "environment": {"HOME": "/tmp"},  # noqa: S108
    "user": "10001:10001",
    "read_only_root": True,
    "memory_bytes": 512 * MB,
    "memory_and_swap_bytes": 512 * MB,
    "nano_cpus": 1_000_000_000,
    "pids": 128,
    "cap_drop": ("ALL",),
    "security_opt": ("no-new-privileges:true",),
    "ulimits": {"core": 0, "nofile": 1024, "fsize": 300 * MB},
    "log_bytes": MB,
    "log_files": 2,
    "labels": {"codesage.sandbox": "true", "codesage.sandbox.run": "7"},
}


def test_the_install_container() -> None:
    spec = install()
    assert vars(spec) == {
        **SHARED,
        "name": "codesage_sandbox_install_1",
        "command": spec.command,
        # Only the internal one.
        "network": "codesage_sandbox_egress",
        "seconds": 120.0,
        # No code of the repository, and no socket of Docker.
        "mounts": (
            Mount(WORK / "input" / "requirements.txt", "/in/requirements.txt", True),
            Mount(WORK / "wheels", "/wheels", False),
        ),
        "tmpfs": {"/tmp": f"rw,nosuid,nodev,mode=1777,noexec,size={300 * MB}"},  # noqa: S108
    }


def test_pip_downloads_wheels_from_one_place_through_the_proxy() -> None:
    command = list(install().command)
    assert command[:5] == ["python", "-I", "-m", "pip", "download"]
    assert "--only-binary=:all:" in command
    assert "--isolated" in command
    assert command[command.index("--index-url") + 1] == "https://pypi.org/simple"
    proxy = command[command.index("--proxy") + 1]
    # An address and no name. test_compose_file compares it with the one of the proxy.
    assert proxy == "http://172.30.240.2:3128"


def test_the_test_container() -> None:
    spec = run_test()
    assert vars(spec) == {
        **SHARED,
        "name": "codesage_sandbox_test_1",
        "command": (
            "python",
            "-I",
            "/sandbox/run_tests.py",
            "/src/backend/src",
            "/tests/test_codesage_x.py",
            "--packages",
        ),
        "network": "none",
        "seconds": 60.0,
        # Everything of ours can only be read.
        "mounts": (
            Mount(WORK / "source", "/src", True),
            Mount(WORK / "tests" / "1", "/tests", True),
            Mount(WORK / "input" / "requirements.txt", "/in/requirements.txt", True),
            Mount(WORK / "wheels", "/wheels", True),
        ),
        "tmpfs": {
            "/work": f"rw,nosuid,nodev,mode=1777,size={320 * MB}",
            "/tmp": f"rw,nosuid,nodev,mode=1777,noexec,size={64 * MB}",  # noqa: S108
        },
    }


def test_without_packages_nothing_is_installed() -> None:
    spec = run_test(packages=False, root="")
    assert "--packages" not in spec.command
    assert spec.command[3] == "/src"
    assert [mount.target for mount in spec.mounts] == ["/src", "/tests"]


def test_no_container_has_both_the_code_and_a_network() -> None:
    for spec in (install(), run_test(), run_test(packages=False)):
        has_code = any(mount.target == "/src" for mount in spec.mounts)
        assert has_code == (spec.network == "none")
        assert "docker.sock" not in str(asdict(spec))


def test_what_is_in_memory_fits_into_the_memory() -> None:
    for spec in (install(), run_test()):
        sizes = [int(options.split("size=")[1]) for options in spec.tmpfs.values()]
        assert sum(sizes) < spec.memory_bytes


def test_production_has_gvisor_and_no_choice() -> None:
    assert runtime_for(Environment.PRODUCTION) == "runsc"
    assert runtime_for(Environment.LOCAL) == runtime_for(Environment.TEST) == "runc"


@pytest.mark.parametrize(
    ("path", "root"),
    [
        ("prices.py", ""),
        ("shop/prices.py", ""),
        ("backend/src/app/x.py", "backend/src"),
        ("src/app/__init__.py", "src"),
        ("my-app/pkg/mod.py", "my-app"),
        ("a/src/b/src/c/d.py", "a/src/b/src"),
    ],
)
def test_the_root_is_where_the_module_name_begins(path: str, root: str) -> None:
    module = module_name(path)
    assert module is not None
    assert import_root(path, module) == root


def test_a_module_of_another_file() -> None:
    with pytest.raises(ValueError, match="not in this file"):
        import_root("shop/prices.py", "shop.other")
