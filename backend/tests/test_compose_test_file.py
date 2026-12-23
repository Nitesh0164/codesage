"""Guard tests for backend/docker-compose.test.yml (TEST database and Redis).

Like the guards for the main Compose file, these read YAML as plain data;
no Docker daemon is involved. They pin down the isolation promises:

- the test services are a different Compose project, with other containers,
  network and ports than the development stack, and share nothing with it;
- their data lives in memory only (tmpfs or no persistence, no volume);
- the file contains no Compose variable, so no ``.env`` value can reach it;
- its credentials are the labelled dummy values the tests use.
"""

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from support.database import (
    DEV_DB_PORT,
    TEST_DB_HOST,
    TEST_DB_NAME,
    TEST_DB_PASSWORD,
    TEST_DB_PORT,
    TEST_DB_USER,
)
from support.redis import (
    DEV_REDIS_PORT,
    TEST_REDIS_HOST,
    TEST_REDIS_MAXMEMORY_BYTES,
    TEST_REDIS_PASSWORD,
    TEST_REDIS_PORT,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
TEST_COMPOSE_FILE = BACKEND_DIR / "docker-compose.test.yml"
MAIN_COMPOSE_FILE = BACKEND_DIR.parent / "docker-compose.yml"
PYPROJECT_FILE = BACKEND_DIR / "pyproject.toml"

TEST_COMPOSE_TEXT = TEST_COMPOSE_FILE.read_text(encoding="utf-8")


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


TEST_COMPOSE = _load(TEST_COMPOSE_FILE)
MAIN_COMPOSE = _load(MAIN_COMPOSE_FILE)
SERVICE: dict[str, Any] = TEST_COMPOSE["services"]["postgres-test"]
REDIS: dict[str, Any] = TEST_COMPOSE["services"]["redis-test"]
ALL_SERVICES: dict[str, dict[str, Any]] = TEST_COMPOSE["services"]
POE_TASKS: dict[str, Any] = tomllib.loads(PYPROJECT_FILE.read_text(encoding="utf-8"))[
    "tool"
]["poe"]["tasks"]


def _commands(task: Any) -> list[str]:
    """Every command line a poe task runs."""
    if isinstance(task, str):
        return [task]
    if "sequence" in task:
        return [step["cmd"] for step in task["sequence"]]
    return [task.get("cmd") or task["shell"]]


# --- A separate project that shares nothing ----------------------------------


def test_it_is_a_different_compose_project() -> None:
    assert TEST_COMPOSE["name"] == "codesage_test"
    assert TEST_COMPOSE["name"] != MAIN_COMPOSE["name"]


def test_it_defines_only_the_two_test_services() -> None:
    assert set(TEST_COMPOSE["services"]) == {"postgres-test", "redis-test"}
    assert SERVICE["container_name"] == "codesage_postgres_test"
    assert REDIS["container_name"] == "codesage_redis_test"


def test_names_do_not_collide_with_the_development_stack() -> None:
    main_containers = {
        service["container_name"] for service in MAIN_COMPOSE["services"].values()
    }
    main_networks = {network["name"] for network in MAIN_COMPOSE["networks"].values()}
    test_networks = {network["name"] for network in TEST_COMPOSE["networks"].values()}

    for service in ALL_SERVICES.values():
        assert service["container_name"] not in main_containers
        assert service["container_name"].startswith("codesage_")
        assert service["container_name"].endswith("_test")
    assert test_networks == {"codesage_test"}
    assert test_networks.isdisjoint(main_networks)
    assert not set(TEST_COMPOSE["services"]) & set(MAIN_COMPOSE["services"])


def test_network_is_its_own_and_not_shared() -> None:
    for service in ALL_SERVICES.values():
        assert service["networks"] == ["default"]
    for network in TEST_COMPOSE["networks"].values():
        # `external: true` would join a network another project created.
        assert "external" not in network


def test_it_publishes_only_the_test_port_on_loopback() -> None:
    assert SERVICE["ports"] == [f"{TEST_DB_HOST}:{TEST_DB_PORT}:5432"]

    main_ports = " ".join(
        port
        for service in MAIN_COMPOSE["services"].values()
        for port in service.get("ports", [])
    )
    assert str(DEV_DB_PORT) in main_ports
    assert str(TEST_DB_PORT) not in main_ports


# --- Data lives in memory only -----------------------------------------------


def test_it_has_no_volume_at_all() -> None:
    # No named volume, no host folder, no Docker socket: nothing from the
    # machine, and above all not the development data volume, can be mounted.
    assert "volumes" not in TEST_COMPOSE
    for service in ALL_SERVICES.values():
        assert "volumes" not in service
        assert "volumes_from" not in service


def test_data_directory_is_a_size_limited_tmpfs() -> None:
    (mount,) = SERVICE["tmpfs"]
    path, _, options = mount.partition(":")

    assert path == "/var/lib/postgresql/data"
    assert re.fullmatch(r"size=\d+m", options)


# --- No .env, labelled dummy credentials ---------------------------------------


def test_file_contains_no_compose_variable() -> None:
    # Without a single `$`, nothing from .env or the shell can be
    # interpolated, whatever Compose happens to load.
    assert "$" not in TEST_COMPOSE_TEXT
    assert "env_file" not in TEST_COMPOSE_TEXT


def test_credentials_are_the_labelled_dummy_values() -> None:
    environment = SERVICE["environment"]

    assert environment == {
        "POSTGRES_USER": TEST_DB_USER,
        "POSTGRES_DB": TEST_DB_NAME,
        "POSTGRES_PASSWORD": TEST_DB_PASSWORD,
    }
    for word in ("dummy", "test-only", "not-a-secret"):
        assert word in environment["POSTGRES_PASSWORD"]
    assert "DUMMY, TEST-ONLY" in TEST_COMPOSE_TEXT
    # The application refuses passwords shorter than 32 characters.
    assert len(TEST_DB_PASSWORD) >= 32


def test_dummy_password_appears_nowhere_in_the_development_stack() -> None:
    assert TEST_DB_PASSWORD not in MAIN_COMPOSE_FILE.read_text(encoding="utf-8")
    env_example = (BACKEND_DIR.parent / ".env.example").read_text(encoding="utf-8")
    assert TEST_DB_PASSWORD not in env_example


# --- Same hardening as the development services --------------------------------


def test_image_is_the_pinned_development_image() -> None:
    assert SERVICE["image"] == MAIN_COMPOSE["services"]["postgres"]["image"]
    assert re.fullmatch(r"postgres:\d+\.\d+-alpine", SERVICE["image"])


def test_it_is_limited_and_unprivileged() -> None:
    limits = SERVICE["deploy"]["resources"]["limits"]

    assert limits["memory"] == "256M"
    assert float(limits["cpus"]) <= 0.5
    assert "no-new-privileges:true" in SERVICE["security_opt"]
    for option in ("privileged", "network_mode", "pid", "ipc", "cap_add"):
        assert option not in SERVICE
    assert SERVICE["restart"] == "no"
    assert SERVICE["logging"]["options"]["max-size"]


def test_tmpfs_fits_inside_the_memory_limit() -> None:
    (mount,) = SERVICE["tmpfs"]
    tmpfs_mib = int(re.search(r"size=(\d+)m", mount).group(1))  # type: ignore[union-attr]

    # tmpfs pages are charged to the container's memory limit.
    assert tmpfs_mib < 256


def test_healthcheck_needs_no_password() -> None:
    kind, command = SERVICE["healthcheck"]["test"]

    assert kind == "CMD-SHELL"
    assert command.startswith("pg_isready -q -h 127.0.0.1")
    assert TEST_DB_PASSWORD not in command


# --- The test Redis ------------------------------------------------------------


def _redis_options() -> dict[str, str]:
    """`redis-server --name value ...` as a dictionary."""
    command = REDIS["command"]
    assert command[0] == "redis-server"
    arguments = command[1:]
    assert len(arguments) % 2 == 0
    return dict(zip(arguments[0::2], arguments[1::2], strict=True))


def test_redis_publishes_only_the_test_port_on_loopback() -> None:
    assert REDIS["ports"] == [f"{TEST_REDIS_HOST}:{TEST_REDIS_PORT}:6379"]

    main_ports = " ".join(
        port
        for service in MAIN_COMPOSE["services"].values()
        for port in service.get("ports", [])
    )
    assert str(DEV_REDIS_PORT) in main_ports
    assert str(TEST_REDIS_PORT) not in main_ports
    assert TEST_REDIS_PORT != DEV_REDIS_PORT


def test_redis_never_writes_to_disk() -> None:
    options = _redis_options()

    # No snapshots and no append-only file: nothing survives a restart.
    assert options["--save"] == ""
    assert options["--appendonly"] == "no"
    assert "tmpfs" not in REDIS


def test_redis_memory_marker_matches_the_fixture_guard() -> None:
    options = _redis_options()

    # The fixture empties Redis only if the server reports exactly this
    # limit; the development Redis has a different one.
    megabytes = re.fullmatch(r"(\d+)mb", options["--maxmemory"])
    assert megabytes is not None
    assert int(megabytes.group(1)) * 1024 * 1024 == TEST_REDIS_MAXMEMORY_BYTES
    assert options["--maxmemory-policy"] == "noeviction"
    main_redis = str(MAIN_COMPOSE["services"]["redis"])
    assert f"maxmemory {megabytes.group(1)}mb" not in main_redis


def test_redis_credentials_are_the_labelled_dummy_values() -> None:
    assert _redis_options()["--requirepass"] == TEST_REDIS_PASSWORD
    assert REDIS["environment"] == {"REDISCLI_AUTH": TEST_REDIS_PASSWORD}
    for word in ("dummy", "test-only", "not-a-secret"):
        assert word in TEST_REDIS_PASSWORD
    assert len(TEST_REDIS_PASSWORD) >= 32
    assert TEST_REDIS_PASSWORD != TEST_DB_PASSWORD
    # Each of the three places the dummy appears carries the label nearby.
    assert TEST_COMPOSE_TEXT.count("DUMMY, TEST-ONLY") >= 3


def test_redis_dummy_password_appears_nowhere_in_the_development_stack() -> None:
    assert TEST_REDIS_PASSWORD not in MAIN_COMPOSE_FILE.read_text(encoding="utf-8")
    env_example = (BACKEND_DIR.parent / ".env.example").read_text(encoding="utf-8")
    assert TEST_REDIS_PASSWORD not in env_example


def test_redis_image_is_the_pinned_development_image() -> None:
    assert REDIS["image"] == MAIN_COMPOSE["services"]["redis"]["image"]
    assert re.fullmatch(r"redis:\d+\.\d+\.\d+-alpine", REDIS["image"])


def test_redis_is_limited_and_unprivileged() -> None:
    limits = REDIS["deploy"]["resources"]["limits"]

    assert limits["memory"] == "64M"
    assert float(limits["cpus"]) <= 0.25
    # Redis may use 32 MB; the container limit leaves room above that.
    assert TEST_REDIS_MAXMEMORY_BYTES < 64 * 1024 * 1024
    assert "no-new-privileges:true" in REDIS["security_opt"]
    for option in ("privileged", "network_mode", "pid", "ipc", "cap_add"):
        assert option not in REDIS
    assert REDIS["restart"] == "no"
    assert REDIS["logging"]["options"]["max-size"]


def test_redis_healthcheck_does_not_contain_the_password() -> None:
    kind, command = REDIS["healthcheck"]["test"]

    assert kind == "CMD-SHELL"
    assert command == "redis-cli ping | grep -q PONG"
    assert TEST_REDIS_PASSWORD not in command


# --- poe tasks ---------------------------------------------------------------


@pytest.mark.parametrize("task", ["test-up", "test-down"])
def test_test_tasks_use_only_the_test_compose_file(task: str) -> None:
    (command,) = _commands(POE_TASKS[task])

    assert "--file docker-compose.test.yml" in command
    # They run in backend/, where no .env exists; never in the repo root.
    assert "cwd" not in POE_TASKS[task]
    assert "--env-file" not in command


@pytest.mark.parametrize("task", sorted(POE_TASKS))
def test_no_poe_task_deletes_volumes_images_or_prunes(task: str) -> None:
    for command in _commands(POE_TASKS[task]):
        words = command.split()
        assert "-v" not in words, task
        assert "--volumes" not in words, task
        assert "--rmi" not in words, task
        assert "prune" not in words, task
        assert "--remove-orphans" not in words, task
