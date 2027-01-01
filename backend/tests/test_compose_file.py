"""Guard tests for docker-compose.yml.

They read the YAML file as plain data. No Docker daemon is involved, so they
are ordinary unit tests. Each test turns one rule from CLAUDE.md into a check
that fails the build when someone breaks the rule later:

- isolation from other local projects (names, ports, no shared resources);
- a memory and a CPU limit on every service;
- the network layout that keeps the database away from the internet and
  from the sandbox;
- passwords that are required and never part of a command line.
"""

import re
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Any

import pytest
import yaml

COMPOSE_FILE = Path(__file__).resolve().parents[2] / "docker-compose.yml"

PREFIX = "codesage_"

DEV_SERVICES = {"postgres", "redis"}
PROD_SERVICES = {"api", "worker", "egress-proxy", "caddy"}

# Which service may talk on which network. This table IS the network design.
EXPECTED_NETWORKS = {
    "postgres": {"backend"},
    "redis": {"backend"},
    "api": {"backend", "edge"},
    "worker": {"backend"},
    "egress-proxy": {"sandbox_egress", "egress_out"},
    "caddy": {"edge"},
}

# Every published port in the file. Anything else is a failure.
EXPECTED_PORTS = {
    "postgres": ["127.0.0.1:${POSTGRES_PORT:-55432}:5432"],
    "redis": ["127.0.0.1:${REDIS_PORT:-56379}:6379"],
    "caddy": ["80:80", "443:443"],
}

# Floating tags used by DocuMind. Pulling them for CodeSage would move the
# tag that DocuMind's containers are created from.
FORBIDDEN_IMAGES = {"postgres:16-alpine", "redis:7-alpine"}

# Development services share the Docker VM with DocuMind.
DEV_MEMORY_BUDGET_MIB = 1024

# A `$` that Compose would expand: not doubled (`$$` is the escape that
# leaves the variable for the shell inside the container).
COMPOSE_INTERPOLATION = re.compile(r"(?<!\$)\$(?=[A-Za-z_{])")


def _load() -> dict[str, Any]:
    data = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


COMPOSE = _load()
SERVICES: dict[str, dict[str, Any]] = COMPOSE["services"]
VOLUMES: dict[str, dict[str, Any]] = COMPOSE["volumes"]
NETWORKS: dict[str, dict[str, Any]] = COMPOSE["networks"]

all_services = pytest.mark.parametrize("name", sorted(SERVICES))


def _memory_mib(value: str) -> int:
    match = re.fullmatch(r"(\d+)([MG])", value)
    assert match, f"memory limit {value!r} must look like 512M or 1G"
    amount, unit = int(match.group(1)), match.group(2)
    return amount * 1024 if unit == "G" else amount


def _strings(value: Any) -> list[str]:
    """Flatten a command or healthcheck (string or list) into strings."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value]


# --- Isolation ---------------------------------------------------------------


def test_project_name_is_codesage() -> None:
    assert COMPOSE["name"] == "codesage"


def test_services_are_exactly_the_planned_ones() -> None:
    assert set(SERVICES) == DEV_SERVICES | PROD_SERVICES


@all_services
def test_container_name_has_codesage_prefix(name: str) -> None:
    assert SERVICES[name]["container_name"].startswith(PREFIX)


@pytest.mark.parametrize("kind", ["volumes", "networks"])
def test_volumes_and_networks_are_named_codesage_and_not_shared(kind: str) -> None:
    for key, definition in COMPOSE[kind].items():
        assert definition["name"].startswith(PREFIX), f"{kind}.{key}"
        # `external: true` would attach to a resource another project owns.
        assert "external" not in definition, f"{kind}.{key}"


@all_services
def test_every_mount_is_a_declared_named_volume(name: str) -> None:
    for mount in SERVICES[name].get("volumes", []):
        source = str(mount).split(":", maxsplit=1)[0]
        # A host path or the Docker socket would not be a key of `volumes:`.
        assert source in VOLUMES, f"{name} mounts {source!r}"


def test_only_expected_ports_are_published() -> None:
    published = {
        name: service["ports"]
        for name, service in SERVICES.items()
        if "ports" in service
    }

    assert published == EXPECTED_PORTS


@all_services
def test_no_service_escapes_container_isolation(name: str) -> None:
    service = SERVICES[name]

    for option in ("privileged", "network_mode", "pid", "ipc", "cap_add"):
        assert option not in service, f"{name} sets {option}"
    assert "no-new-privileges:true" in service["security_opt"]


# --- Resource limits ---------------------------------------------------------


@all_services
def test_service_has_memory_and_cpu_limit(name: str) -> None:
    limits = SERVICES[name]["deploy"]["resources"]["limits"]

    assert _memory_mib(limits["memory"]) > 0
    assert float(limits["cpus"]) > 0


def test_dev_services_fit_the_memory_budget() -> None:
    total = sum(
        _memory_mib(SERVICES[name]["deploy"]["resources"]["limits"]["memory"])
        for name in DEV_SERVICES
    )

    assert total <= DEV_MEMORY_BUDGET_MIB


@all_services
def test_service_logs_are_size_capped(name: str) -> None:
    options = SERVICES[name]["logging"]["options"]

    assert options["max-size"]
    assert int(options["max-file"]) >= 1


# --- Profiles and images -----------------------------------------------------


@all_services
def test_only_dev_services_start_without_a_profile(name: str) -> None:
    profiles = SERVICES[name].get("profiles")

    if name in DEV_SERVICES:
        assert profiles is None
    else:
        assert profiles == ["prod"]


@pytest.mark.parametrize("name", sorted(DEV_SERVICES))
def test_dev_services_do_not_restart_by_default(name: str) -> None:
    # They must not come back with Docker Desktop and take memory unasked.
    assert SERVICES[name]["restart"] == "${CODESAGE_RESTART_POLICY:-no}"


@all_services
def test_image_is_pinned(name: str) -> None:
    service = SERVICES[name]
    image: str = service["image"]

    assert image not in FORBIDDEN_IMAGES
    if "build" in service:
        # Built by us: must carry the prefix and an explicit tag.
        assert re.fullmatch(rf"{PREFIX}[a-z_]+:[a-z0-9.]+", image), image
        assert not image.endswith(":latest")
    else:
        # Pulled: exact version, never a floating tag.
        assert re.fullmatch(r"[a-z]+:\d+\.\d+(\.\d+)?-alpine", image), image


# --- Network layout ----------------------------------------------------------


def test_each_service_is_on_exactly_its_planned_networks() -> None:
    actual = {name: set(service["networks"]) for name, service in SERVICES.items()}

    assert actual == EXPECTED_NETWORKS


def test_only_the_sandbox_network_is_internal() -> None:
    internal = {key for key, network in NETWORKS.items() if network.get("internal")}

    assert internal == {"sandbox_egress"}


def test_the_host_has_no_address_in_the_sandbox_network() -> None:
    """``internal`` alone would leave it one, and with it a way to its services."""
    options = NETWORKS["sandbox_egress"]["driver_opts"]
    assert options == {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}
    assert not NETWORKS["sandbox_egress"].get("enable_ipv6", False)


def test_the_firewall_names_the_addresses_of_this_file() -> None:
    script = (COMPOSE_FILE.parent / "infra/sandbox-firewall.sh").read_text("utf-8")
    (pool,) = NETWORKS["sandbox_egress"]["ipam"]["config"]
    proxy = SERVICES["egress-proxy"]["networks"]["sandbox_egress"]["ipv4_address"]
    assert f"\nSUBNET={pool['subnet']}\n" in script
    assert f"\nPROXY={proxy}\n" in script
    assert ip_address(proxy) in ip_network(pool["subnet"])


def test_nothing_in_the_file_gets_the_docker_socket() -> None:
    assert "docker.sock" not in COMPOSE_FILE.read_text(encoding="utf-8")


# --- Secrets -----------------------------------------------------------------


@all_services
def test_secret_variables_are_required(name: str) -> None:
    environment: dict[str, str] = SERVICES[name].get("environment", {})

    for key, value in environment.items():
        if "PASSWORD" in key or "AUTH" in key:
            # ${VAR:?message}: Compose refuses to start if VAR is empty.
            assert re.fullmatch(r"\$\{[A-Z_]+:\?.+\}", value), f"{name}.{key}"


@all_services
def test_compose_never_expands_variables_into_a_command_line(name: str) -> None:
    service = SERVICES[name]
    texts = [
        *_strings(service.get("command")),
        *_strings(service.get("entrypoint")),
        *_strings(service.get("healthcheck", {}).get("test")),
    ]

    for text in texts:
        # Anything Compose expands here would be visible in `docker ps` and
        # `docker inspect`. Variables must be written as `$$NAME`.
        assert not COMPOSE_INTERPOLATION.search(text), f"{name}: {text!r}"


@pytest.mark.parametrize("name", sorted(DEV_SERVICES))
def test_dev_services_have_a_healthcheck(name: str) -> None:
    assert SERVICES[name]["healthcheck"]["test"][0] == "CMD-SHELL"
