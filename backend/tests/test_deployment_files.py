"""The Caddyfile, the image around it, and what is installed on the production machine.

Read as text. That they work was tried with the programs themselves; these tests only
notice when somebody takes a wall away later.
"""

import re
from pathlib import Path
from typing import Any

import yaml

from app.core.body_limit import MAX_BODY_BYTES
from app.core.config import Environment
from app.sandbox.specs import runtime_for

ROOT = Path(__file__).resolve().parents[2]


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _code(name: str) -> str:
    """Without the comments."""
    lines = _read(name).splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


CADDY = _code("frontend/Caddyfile")
SANDBOX_UNIT = _code("infra/codesage-sandbox-worker.service")
COMPOSE: dict[str, Any] = yaml.safe_load(_read("docker-compose.yml"))


def _block(name: str) -> str:
    """What stands between ``name {`` and the brace on the same level."""
    found = re.search(
        rf"^(\t*){re.escape(name)} \{{\n(.*?)^\1\}}", CADDY, re.MULTILINE | re.DOTALL
    )
    assert found, name
    return found.group(2)


# --- Caddy ---------------------------------------------------------------------------


def test_caddy_says_who_is_calling_and_the_caller_does_not() -> None:
    api = _block("(api)")
    assert "reverse_proxy api:8100" in api
    # Set, not added to what came in.
    assert re.findall(r"header_up (.*)", api) == [
        "X-Forwarded-For {remote_host}",
        "-Forwarded",
        "-X-Real-IP",
    ]
    assert "trusted_proxies" not in CADDY


def test_only_these_addresses_go_to_the_api() -> None:
    assert "@api path /api /api/* /auth /auth/* /webhooks /webhooks/*\n" in CADDY
    assert CADDY.count("import api") == 2
    assert CADDY.count("reverse_proxy") == 1


def test_bodies_are_limited_in_front() -> None:
    assert "max_size {$WEBHOOK_MAX_BODY_BYTES:1048576}" in _block(
        "handle /webhooks/github"
    )
    # Not below the limit of the API, which has the better answer.
    found = re.search(r"max_size (\d+)KiB", _block("handle @api"))
    assert found and int(found.group(1)) * 1024 >= MAX_BODY_BYTES


def test_no_address_is_ever_logged() -> None:
    """It can hold the code of a sign-in."""
    site = _block("{$APP_BASE_URL}")
    assert not re.search(r"^\s*log\b", site, re.MULTILINE)
    assert "request delete" in _block("log")
    assert CADDY.count("output ") == 1


def test_the_policy_allows_no_inline_script_or_style() -> None:
    policies = re.findall(r'Content-Security-Policy "([^"]*)"', CADDY)
    assert len(policies) == 2
    for policy in policies:
        rules = dict(rule.split(" ", 1) for rule in policy.split("; "))
        assert rules["default-src"] == rules["frame-ancestors"] == "'none'"
        # Ours or nothing: no other server, no `unsafe-...`, no wildcard.
        assert set(rules.values()) <= {"'none'", "'self'"}
    assert "script-src 'self'" in policies[1]


def test_the_page_fits_the_policy() -> None:
    page = _read("frontend/index.html")
    assert re.findall(r"<script(.*?)</script>", page, re.DOTALL) == [
        ' type="module" src="/src/main.tsx">'
    ]
    assert (
        "<style" not in page and " style=" not in page and " on" + "load=" not in page
    )
    # The library for dialogs wants a style element for this. It is blocked.
    assert "body[data-scroll-locked]" in _read("frontend/src/index.css")


def test_the_headers_are_on_every_answer() -> None:
    headers = _block("(headers)")
    for wanted in (
        'Strict-Transport-Security "max-age=31536000"',
        'X-Content-Type-Options "nosniff"',
        'X-Frame-Options "DENY"',
        'Referrer-Policy "no-referrer"',
    ):
        assert wanted in headers
    # Also on those that Caddy makes itself.
    assert CADDY.count("import headers") == 2
    assert "import headers" in _block("handle_errors")
    assert "admin off" in CADDY


def test_the_image_of_caddy_is_pinned_and_checks_itself() -> None:
    dockerfile = _code("frontend/Dockerfile")
    images = re.findall(r"^FROM (?:--platform=\S+ )?(\S+)", dockerfile, re.MULTILINE)
    assert len(images) == 2
    for image in images:
        assert re.search(r":\d+\.\d+\.\d+[a-z0-9-]*@sha256:[0-9a-f]{64}$", image), image
    assert "npm ci" in dockerfile and "npm install" not in dockerfile
    assert "caddy validate" in dockerfile
    assert dockerfile.index("USER 10002:10002") < dockerfile.index("caddy validate")
    for word in ("PASSWORD", "SECRET", "TOKEN", "API_KEY", "ARG "):
        assert word not in dockerfile, word


# --- The machine ---------------------------------------------------------------------


def test_the_sandbox_worker_starts_behind_the_firewall() -> None:
    before = re.findall(r"^ExecStartPre=(.*)$", SANDBOX_UNIT, re.MULTILINE)
    # Only looked at: another service sets them. Without `-`: if it fails, no start.
    assert before == ["+/bin/sh /opt/codesage/infra/sandbox-firewall.sh --check"]
    both = "docker.service codesage-firewall.service"
    assert f"\nAfter={both} " in SANDBOX_UNIT
    assert f"\nRequires={both}\n" in SANDBOX_UNIT


def test_the_sandbox_worker_uses_gvisor_whatever_the_settings_file_says() -> None:
    """``Environment=`` would lose against ``EnvironmentFile=``. This does not."""
    (start,) = re.findall(r"^ExecStart=(.*)$", SANDBOX_UNIT, re.MULTILINE)
    assert start == (
        "/usr/bin/env APP_ENV=production "
        "/opt/codesage/backend/.venv/bin/python -m app.jobs.sandbox_worker"
    )
    assert runtime_for(Environment.PRODUCTION) == "runsc"


def test_the_firewall_comes_back_with_docker() -> None:
    unit = _code("infra/codesage-firewall.service")
    script = "/bin/sh /opt/codesage/infra/sandbox-firewall.sh"
    assert re.findall(r"^ExecStart=(.*)$", unit, re.MULTILINE) == [
        script,
        f"{script} --check",
    ]
    assert "PartOf=docker.service\n" in unit
    assert "After=docker.service\n" in unit


def test_docker_sees_the_folder_of_the_sandbox_worker() -> None:
    assert "PrivateTmp" not in SANDBOX_UNIT
    folder = "/var/lib/codesage-sandbox"
    assert f"Environment=TMPDIR={folder}\n" in SANDBOX_UNIT
    # Not the repository: a .env there would be read a second time.
    assert f"WorkingDirectory={folder}\n" in SANDBOX_UNIT
    assert "StateDirectory=codesage-sandbox\n" in SANDBOX_UNIT


def test_the_sandbox_worker_has_a_user_of_its_own() -> None:
    assert "User=codesage-sandbox\n" in SANDBOX_UNIT
    assert "NoNewPrivileges=yes" in SANDBOX_UNIT
    # About the API only. The second is refused without the first.
    assert "UnsetEnvironment=PUBLIC_SIGN_IN_ENABLED TRUSTED_PROXY_IP\n" in SANDBOX_UNIT


def test_a_backup_stays_on_the_machine() -> None:
    script = _code("infra/backup-postgres.sh")
    assert script.startswith("set -eu\numask 077\n")
    for word in ("curl", "wget", "scp", "rsync", "rclone", "ssh ", "http"):
        assert word not in script, word
    # The password is in the container already, and the phrase is a file.
    assert "PASSWORD" not in script
    assert "--passphrase-file" in script and "--passphrase " not in script
    container = COMPOSE["services"]["postgres"]["container_name"]
    assert f"BACKUP_CONTAINER:-{container}" in script


def test_the_steps_say_that_sign_in_is_closed() -> None:
    steps = _read("docs/deploy.md")
    assert "PUBLIC_SIGN_IN_ENABLED" in steps
    opening = steps.index("PUBLIC_SIGN_IN_ENABLED=true")
    for check in ("X-Forwarded-For", "Strict-Transport-Security", "Secure"):
        assert steps.index(check) < opening, check
    # Nobody new gets in between the opening and the look at the cookies.
    assert steps.index("signups_enabled = false") < opening


def test_nobody_is_told_to_run_a_script_from_the_internet_as_root() -> None:
    steps = _read("docs/deploy.md")
    assert "curl -LsSf" not in steps and "| sudo sh" not in steps
    # uv comes from the image that is pinned for the build.
    found = re.search(r"--from=(ghcr\.io/astral-sh/uv:\S+@sha256:[0-9a-f]{64}) ",
                      _read("backend/Dockerfile"))  # fmt: skip
    assert found and found.group(1) in steps


def test_a_restored_database_is_closed_before_it_gets_the_name() -> None:
    steps = _read("docs/runbook.md").split("## Restoring a backup")[1]
    order = [
        "disable --now codesage-sandbox-worker",
        "cp infra/after-restore.sql",
        "pg_restore -U codesage -d codesage_restored",
        "POSTGRES_DB=codesage_restored migrate",
        "-U codesage -d codesage_restored",
        "RENAME TO codesage_before_restore",
        "up --detach --build --wait",
        "enable --now codesage-sandbox-worker",
        "model_prices",
        "BACKUP_DATABASE=codesage_before_restore",
    ]
    place = 0
    for step in order:
        place = steps.index(step, place) + 1
