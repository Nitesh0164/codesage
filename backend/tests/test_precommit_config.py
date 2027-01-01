"""Guard tests for .pre-commit-config.yaml, .secrets.baseline and the
Docker build context.

They keep the commit-time safety net from being loosened quietly: the hooks
exist, external hooks are pinned, forbidden files are really matched, and
nobody can hide a real secret by adding it to the baseline.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG = yaml.safe_load(
    (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
)
BASELINE = json.loads((REPO_ROOT / ".secrets.baseline").read_text(encoding="utf-8"))

HOOKS: dict[str, dict[str, Any]] = {
    hook["id"]: {**hook, "repo": repo["repo"]}
    for repo in CONFIG["repos"]
    for hook in repo["hooks"]
}


# --- The hooks exist -----------------------------------------------------------


@pytest.mark.parametrize(
    "hook_id",
    [
        "forbid-secret-files",
        "detect-secrets",
        "detect-private-key",
        "check-merge-conflict",
        "check-added-large-files",
        "check-yaml",
        "check-toml",
        "end-of-file-fixer",
        "trailing-whitespace",
        "mixed-line-ending",
        "ruff-check",
        "ruff-format",
        "mypy",
        "frontend-lint",
        "frontend-typecheck",
    ],
)
def test_hook_is_configured(hook_id: str) -> None:
    assert hook_id in HOOKS


def test_external_hook_repositories_are_pinned_to_an_exact_version() -> None:
    external = [repo for repo in CONFIG["repos"] if repo["repo"] != "local"]

    assert [repo["repo"] for repo in external] == [
        "https://github.com/pre-commit/pre-commit-hooks"
    ]
    for repo in external:
        # A tag like v6.0.0 or a full SHA; never a branch such as `main`.
        assert re.fullmatch(r"v\d+\.\d+\.\d+|[0-9a-f]{40}", repo["rev"])


def test_python_hooks_use_the_locked_tool_versions() -> None:
    for hook_id in ("detect-secrets", "ruff-check", "ruff-format", "mypy"):
        entry: str = HOOKS[hook_id]["entry"]
        # `uv run --locked` = the versions in backend/uv.lock, same as CI.
        assert entry.startswith("uv run --locked "), hook_id


def test_lint_hooks_match_the_poe_lint_task() -> None:
    assert HOOKS["ruff-check"]["entry"].endswith("ruff check .")
    assert HOOKS["ruff-format"]["entry"].endswith("ruff format --check .")
    assert HOOKS["mypy"]["entry"].endswith("mypy")


# --- Forbidden files -----------------------------------------------------------


def _is_forbidden(path: str) -> bool:
    hook = HOOKS["forbid-secret-files"]
    if re.search(hook["exclude"], path):
        return False
    return re.search(hook["files"], path) is not None


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        "backend/.env",
        ".env.local",
        ".env.production",
        "frontend/.env.development",
        "github-app.private-key.pem",
        "certs/server.key",
        "deploy/id_rsa",
        "id_ed25519",
        "backup.p12",
    ],
)
def test_secret_files_cannot_be_committed(path: str) -> None:
    assert HOOKS["forbid-secret-files"]["language"] == "fail"
    assert _is_forbidden(path)


@pytest.mark.parametrize(
    "path",
    [
        ".env.example",
        "backend/src/app/core/config.py",
        "docs/environment.md",
        "frontend/src/keyboard.ts",
        "backend/tests/test_api_keys.py",
    ],
)
def test_ordinary_files_are_not_blocked(path: str) -> None:
    assert not _is_forbidden(path)


# --- detect-secrets ----------------------------------------------------------


def test_secret_scan_uses_the_baseline_and_skips_only_lockfiles() -> None:
    hook = HOOKS["detect-secrets"]

    assert "--baseline .secrets.baseline" in hook["entry"]
    excluded = hook["exclude"]
    for scanned in (
        "backend/src/app/core/config.py",
        "docker-compose.yml",
        ".env.example",
        ".github/workflows/ci.yml",
        "backend/tests/conftest.py",
    ):
        assert not re.search(excluded, scanned), scanned
    for skipped in ("backend/uv.lock", "frontend/package-lock.json"):
        assert re.search(excluded, skipped), skipped


def test_baseline_hides_no_finding() -> None:
    # The baseline is the list of "known findings to ignore". It must stay
    # empty: a deliberate dummy value is marked where it stands, with a
    # `pragma: allowlist` comment that a reviewer sees in the diff. An entry
    # here would be an invisible exception.
    assert BASELINE["results"] == {}


def test_baseline_keeps_the_important_detectors_switched_on() -> None:
    plugins = {plugin["name"] for plugin in BASELINE["plugins_used"]}

    assert {
        "PrivateKeyDetector",
        "KeywordDetector",
        "GitHubTokenDetector",
        "OpenAIDetector",
        "AWSKeyDetector",
        "SlackDetector",
        "JwtTokenDetector",
        "Base64HighEntropyString",
        "HexHighEntropyString",
    } <= plugins


def test_every_inline_exception_is_labelled_as_a_dummy() -> None:
    """A `pragma: allowlist` may only stand next to a labelled dummy value."""
    offenders: list[str] = []
    candidates = [
        *REPO_ROOT.glob("*.yml"),
        *REPO_ROOT.glob(".env.example"),
        *REPO_ROOT.glob(".github/**/*.yml"),
        *(REPO_ROOT / "backend").glob("*.yml"),
        *(REPO_ROOT / "backend").glob("*.toml"),
        *(REPO_ROOT / "backend" / "src").rglob("*.py"),
        *(REPO_ROOT / "backend" / "tests").rglob("*.py"),
    ]
    marker = "pragma: " + "allowlist"

    for path in candidates:
        if path == Path(__file__).resolve():
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines):
            if marker not in line:
                continue
            relative = path.relative_to(REPO_ROOT).as_posix()
            # Application code never needs an exception.
            if relative.startswith("backend/src/"):
                offenders.append(f"{relative}:{number + 1} (application code)")
                continue
            nearby = " ".join(lines[max(0, number - 5) : number + 1])
            if "DUMMY, TEST-ONLY" not in nearby:
                offenders.append(f"{relative}:{number + 1} (no DUMMY label)")

    assert offenders == []


# --- Docker build context ------------------------------------------------------


def test_dockerignore_is_an_allowlist() -> None:
    lines = [
        line.strip()
        for line in (REPO_ROOT / "backend" / ".dockerignore")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip() and not line.startswith("#")
    ]
    allowed = {line[1:] for line in lines if line.startswith("!")}

    # Everything is ignored first; only these five enter the build context.
    assert lines[0] == "*"
    assert allowed == {"pyproject.toml", "uv.lock", "README.md", "alembic.ini", "src/"}


def test_the_frontend_image_gets_an_allowlist_too() -> None:
    lines = [
        line.strip()
        for line in (REPO_ROOT / "frontend" / ".dockerignore")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert lines[0] == "*"
    assert set(lines[1:]) == {
        "!package.json",
        "!package-lock.json",
        "!index.html",
        "!vite.config.ts",
        "!tsconfig.json",
        "!tsconfig.node.json",
        "!Caddyfile",
        "!src/",
    }


def test_dockerfile_is_pinned_non_root_and_carries_no_secret() -> None:
    dockerfile = (REPO_ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    images = re.findall(r"^(?:FROM|COPY --from=)\s*(\S+)", dockerfile, re.MULTILINE)
    external = [image for image in images if image != "builder"]

    assert external
    for image in external:
        # An exact x.y.z version, never `latest` or a floating minor tag, and the
        # digest: nobody can put something else behind it.
        assert re.search(r":\d+\.\d+\.\d+[a-z0-9-]*@sha256:[0-9a-f]{64}$", image)
    assert "USER 10001:10001" in dockerfile
    assert "--no-dev" in dockerfile
    assert "--locked" in dockerfile
    for word in ("PASSWORD", "SECRET", "TOKEN", "API_KEY", "ARG "):
        assert word not in dockerfile, word
