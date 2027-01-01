"""Guard tests for docker-compose.yml.

They read the YAML file as plain data. No Docker daemon is involved, so they
are ordinary unit tests. Each test turns one rule from CLAUDE.md into a check
that fails the build when someone breaks the rule later:

- isolation from other local projects (names, ports, no shared resources);
- a memory and a CPU limit on every service;
- the network layout that keeps the database away from the internet and
  from the sandbox;
- passwords that are required and never part of a command line;
- production: what runs, with which settings, and without any right it does not need.
"""

import re
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.core.config import DatabaseSettings, Settings
from app.sandbox import specs

COMPOSE_FILE = Path(__file__).resolve().parents[2] / "docker-compose.yml"

PREFIX = "codesage_"

DEV_SERVICES = {"postgres", "redis"}
# With the image of the backend.
APP_SERVICES = {"migrate", "api", "worker", "review-worker"}
PROD_SERVICES = APP_SERVICES | {"egress-proxy", "caddy"}

# Which service may talk on which network. This table IS the network design.
EXPECTED_NETWORKS = {
    "postgres": {"backend"},
    "redis": {"backend"},
    "migrate": {"backend"},
    "api": {"backend", "edge"},
    "worker": {"backend"},
    "review-worker": {"backend"},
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
    # The sandbox asks the proxy by this address as well, and so does the check.
    assert f"http://{proxy}:3128" == specs.PROXY
    assert NETWORKS["sandbox_egress"]["name"] == specs.NETWORK
    egress = (COMPOSE_FILE.parent / "infra/check-egress.py").read_text("utf-8")
    assert f'PROXY = ("{proxy}", 3128)' in egress
    for inside in ("api", "caddy"):
        assert SERVICES[inside]["networks"]["edge"]["ipv4_address"] in egress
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


# --- Production ----------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(PROD_SERVICES))
def test_production_services_can_write_nothing_and_have_no_capability(
    name: str,
) -> None:
    service = SERVICES[name]
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    # Only memory is writable, and nothing in it can be started.
    for mount in service.get("tmpfs", []):
        path, options = mount.split(":")
        assert path == "/tmp"  # noqa: S108
        assert {"noexec", "nosuid", "nodev"} <= set(options.split(","))
    # Nobody raises that again with a user of its own.
    assert "user" not in service


def test_the_migrations_get_the_way_to_the_database_and_nothing_else() -> None:
    environment = SERVICES["migrate"]["environment"]
    assert set(environment) == {key.upper() for key in DatabaseSettings.model_fields}
    assert (environment["POSTGRES_HOST"], environment["POSTGRES_PORT"]) == (
        "postgres",
        "5432",
    )
    assert SERVICES["migrate"]["secrets"] == []


@pytest.mark.parametrize("name", sorted(APP_SERVICES - {"migrate"}))
def test_the_application_gets_every_setting(name: str) -> None:
    """A setting that is forgotten here would silently keep its default."""
    environment = SERVICES[name]["environment"]
    only_one = {
        "api": {"TRUSTED_PROXY_IP", "PUBLIC_SIGN_IN_ENABLED"},
        # Who calls the model. The others start without it, whatever OPENAI_LIVE says.
        "review-worker": {"OPENAI_API_KEY"},
    }
    expected = {field.upper() for field in Settings.model_fields}
    special = set().union(*only_one.values())
    assert special <= expected
    assert set(environment) == expected - special | only_one.get(name, set())
    assert environment["APP_ENV"] == "production"
    assert (environment["POSTGRES_HOST"], environment["POSTGRES_PORT"]) == (
        "postgres",
        "5432",
    )
    assert (environment["REDIS_HOST"], environment["REDIS_PORT"]) == ("redis", "6379")


@pytest.mark.parametrize("name", sorted(APP_SERVICES))
def test_no_value_of_a_secret_or_a_switch_stands_in_the_file(name: str) -> None:
    environment = SERVICES[name]["environment"]
    for key in (
        "GITHUB_APP_CLIENT_SECRET",
        "GITHUB_WEBHOOK_SECRET",
        "TOKEN_ENCRYPTION_KEYS",
        "OPENAI_API_KEY",
        "LANGFUSE_SECRET_KEY",
        # What costs money or opens something: from .env of the owner only.
        "OPENAI_LIVE",
        "REVIEW_GENERATE_TESTS",
        "PUBLIC_SIGN_IN_ENABLED",
        # Required in production, and the application refuses to start without.
        "APP_BASE_URL",
        "GITHUB_APP_CLIENT_ID",
    ):
        # No value: passed on from .env, or not set at all.
        assert environment.get(key) is None, key


def test_the_key_of_the_app_is_a_file_that_only_the_application_gets() -> None:
    (secret,) = COMPOSE["secrets"].items()
    assert secret == (
        "github_app_key",
        {
            # If it is not set, a path that says so in the error of Docker.
            "file": "${GITHUB_APP_PRIVATE_KEY_PATH"
            ":-/GITHUB_APP_PRIVATE_KEY_PATH_is_not_set}"
        },
    )
    for name, service in SERVICES.items():
        expected = ["github_app_key"] if name in APP_SERVICES - {"migrate"} else []
        assert service.get("secrets", []) == expected, name
        if expected:
            path = service["environment"]["GITHUB_APP_PRIVATE_KEY_PATH"]
            assert path == "/run/secrets/github_app_key"


def test_what_each_service_runs() -> None:
    commands = {name: SERVICES[name]["command"] for name in APP_SERVICES}
    assert commands == {
        "migrate": ["alembic", "--config", "/app/alembic.ini", "upgrade", "head"],
        "api": ["python", "-m", "app"],
        "worker": ["python", "-m", "app.jobs.worker"],
        "review-worker": ["python", "-m", "app.jobs.review_worker"],
    }
    # It stores answers that were paid before it ends (LAST_TRY_SECONDS).
    assert SERVICES["review-worker"]["stop_grace_period"] == "30s"


def test_nothing_starts_before_the_migrations_are_done() -> None:
    assert SERVICES["migrate"]["restart"] == "no"
    for name in APP_SERVICES - {"migrate"}:
        needs = SERVICES[name]["depends_on"]
        assert needs["migrate"] == {"condition": "service_completed_successfully"}
        for store in ("postgres", "redis"):
            assert needs[store] == {"condition": "service_healthy"}
    assert SERVICES["caddy"]["depends_on"] == {"api": {"condition": "service_healthy"}}


def test_only_the_address_of_caddy_is_believed() -> None:
    addresses = {
        name: SERVICES[name]["networks"]["edge"]["ipv4_address"]
        for name in ("api", "caddy")
    }
    assert SERVICES["api"]["environment"]["TRUSTED_PROXY_IP"] == addresses["caddy"]
    # Both are fixed, so nobody can be given the one of caddy by chance.
    assert addresses["api"] != addresses["caddy"]
    (pool,) = NETWORKS["edge"]["ipam"]["config"]
    for address in addresses.values():
        assert ip_address(address) in ip_network(pool["subnet"])
    (sandbox,) = NETWORKS["sandbox_egress"]["ipam"]["config"]
    assert not ip_network(pool["subnet"]).overlaps(ip_network(sandbox["subnet"]))


def test_caddy_gets_no_secret_and_checks_its_address() -> None:
    caddy = SERVICES["caddy"]
    assert set(caddy["environment"]) == {"APP_BASE_URL", "WEBHOOK_MAX_BODY_BYTES"}
    default = Settings.model_fields["webhook_max_body_bytes"].default
    assert caddy["environment"]["WEBHOOK_MAX_BODY_BYTES"] == (
        f"${{WEBHOOK_MAX_BODY_BYTES:-{default}}}"
    )
    script = caddy["command"][2]
    assert script.index("exit 1") < script.index("exec caddy run")


def test_development_needs_no_value_of_production() -> None:
    """Compose checks `:?` in the whole file, also for services it does not start."""
    required = re.findall(r"\$\{([A-Z_]+):\?", COMPOSE_FILE.read_text("utf-8"))
    assert set(required) == {"POSTGRES_PASSWORD", "REDIS_PASSWORD"}


@pytest.mark.parametrize("name", sorted(DEV_SERVICES))
def test_dev_services_have_a_healthcheck(name: str) -> None:
    assert SERVICES[name]["healthcheck"]["test"][0] == "CMD-SHELL"
