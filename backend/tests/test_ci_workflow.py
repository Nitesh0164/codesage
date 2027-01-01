"""Guard tests for .github/workflows/ci.yml.

The workflow file is code that runs on GitHub's machines with access to the
repository. These tests read it as plain YAML and fail when one of its
security or cost rules is broken:

- read-only token, no secrets, no dangerous trigger;
- every action pinned to a full commit SHA, from an allowlisted publisher;
- only free standard runners;
- the jobs really run the checks they are named after.
"""

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
CI_FILE = WORKFLOWS_DIR / "ci.yml"
CI_TEXT = CI_FILE.read_text(encoding="utf-8")
# The same file without its comments: what GitHub actually executes.
CI_CODE = "\n".join(
    line.split(" # ")[0]
    for line in CI_TEXT.splitlines()
    if not line.lstrip().startswith("#")
)

# Standard GitHub-hosted runners: free for public repositories. Larger
# runners (names such as `ubuntu-24.04-16core`) and self-hosted runners are
# not in this set on purpose.
FREE_RUNNERS = {"ubuntu-24.04", "ubuntu-24.04-arm"}

# Publishers whose actions may be used. Adding one is a reviewed decision.
ALLOWED_ACTION_OWNERS = {"actions", "astral-sh"}

PINNED_ACTION = re.compile(r"(?P<owner>[\w-]+)/[\w.-]+@[0-9a-f]{40}")


def _load() -> dict[Any, Any]:
    data = yaml.safe_load(CI_TEXT)
    assert isinstance(data, dict)
    return data


WORKFLOW = _load()
JOBS: dict[str, dict[str, Any]] = WORKFLOW["jobs"]
# YAML 1.1 reads the bare key `on` as the boolean True. PyYAML follows that,
# so the triggers are found under True, not under the string "on".
TRIGGERS: dict[str, Any] = WORKFLOW[True]

all_jobs = pytest.mark.parametrize("job", sorted(JOBS))


def _steps(job: str) -> list[dict[str, Any]]:
    steps = JOBS[job]["steps"]
    assert isinstance(steps, list)
    return steps


def _script(job: str) -> str:
    """Every shell command of a job, joined."""
    return "\n".join(step.get("run", "") for step in _steps(job))


# --- Triggers and permissions --------------------------------------------------


def test_this_is_the_only_workflow() -> None:
    # A second workflow file would not be covered by these guards.
    assert sorted(path.name for path in WORKFLOWS_DIR.iterdir()) == ["ci.yml"]


def test_runs_on_pull_requests_and_pushes_to_main_only() -> None:
    assert set(TRIGGERS) == {"pull_request", "push"}
    assert TRIGGERS["push"] == {"branches": ["main"]}
    # pull_request_target runs with a write token and secrets on code from a
    # fork. It must never appear, not even in a comment that gets uncommented.
    assert "pull_request_target" not in CI_TEXT
    assert "workflow_run" not in CI_TEXT


def test_token_is_read_only() -> None:
    assert WORKFLOW["permissions"] == {"contents": "read"}


@all_jobs
def test_no_job_widens_the_permissions(job: str) -> None:
    assert "permissions" not in JOBS[job]


def test_no_secret_and_no_openai_setting_is_used() -> None:
    lowered = CI_CODE.lower()

    assert "secrets." not in lowered
    assert "github_token" not in lowered
    # Not even OPENAI_LIVE=false: the default in the code is the only source.
    assert "openai" not in lowered
    assert "docker login" not in lowered
    assert "--push" not in lowered


def test_ci_never_loads_an_env_file() -> None:
    assert "--env-file" not in CI_TEXT
    assert "env_file" not in CI_TEXT
    for job in JOBS:
        for line in _script(job).splitlines():
            # No step creates, copies or sources a .env file.
            assert ".env" not in line, f"{job}: {line}"


@all_jobs
def test_run_steps_do_not_interpolate_untrusted_event_data(job: str) -> None:
    # `${{ github.event.* }}` inside a shell script is the classic injection:
    # a branch name or PR title becomes part of the command line.
    assert "${{" not in _script(job)


# --- Actions -----------------------------------------------------------------


@all_jobs
def test_actions_are_pinned_to_a_commit_sha_from_an_allowed_owner(job: str) -> None:
    for step in _steps(job):
        if "uses" not in step:
            continue
        match = PINNED_ACTION.fullmatch(step["uses"])
        assert match, f"{job}: {step['uses']} is not pinned to a 40-character SHA"
        assert match.group("owner") in ALLOWED_ACTION_OWNERS, step["uses"]


@all_jobs
def test_checkout_does_not_leave_the_token_on_disk(job: str) -> None:
    checkouts = [
        step for step in _steps(job) if step.get("uses", "").startswith("actions/")
    ]
    checkout = next(
        step for step in checkouts if step["uses"].startswith("actions/checkout@")
    )

    assert checkout["with"]["persist-credentials"] is False


def test_uv_version_matches_the_dockerfile() -> None:
    dockerfile = (REPO_ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    image_version = re.search(r"ghcr\.io/astral-sh/uv:([\d.]+)", dockerfile)
    assert image_version

    for job in ("hygiene", "backend"):
        (setup,) = [
            step
            for step in _steps(job)
            if step.get("uses", "").startswith("astral-sh/setup-uv@")
        ]
        assert setup["with"]["version"] == image_version.group(1)


# --- Runners and limits --------------------------------------------------------


@all_jobs
def test_job_uses_a_free_standard_runner(job: str) -> None:
    assert JOBS[job]["runs-on"] in FREE_RUNNERS


@all_jobs
def test_job_has_a_timeout(job: str) -> None:
    # Without one, a hanging job runs for GitHub's default of six hours.
    assert 1 <= JOBS[job]["timeout-minutes"] <= 20


def test_arm64_job_is_skipped_if_the_repository_becomes_private() -> None:
    # ARM64 standard runners are free for public repositories only.
    assert JOBS["arm64-build"]["if"] == "${{ !github.event.repository.private }}"


def test_a_newer_push_cancels_the_running_one() -> None:
    assert WORKFLOW["concurrency"]["cancel-in-progress"] is True


# --- The jobs do what their names say --------------------------------------------


def test_jobs_are_exactly_the_planned_ones() -> None:
    assert set(JOBS) == {
        "hygiene",
        "backend-tests",
        "backend",
        "frontend",
        "arm64-build",
    }


def test_backend_job_runs_lint_and_the_coverage_gate() -> None:
    script = _script("backend")

    assert "uv sync --locked" in script
    assert "uv run poe lint" in script
    # The gate (fail_under in pyproject.toml) over what all parts measured.
    assert script.index("coverage combine") < script.index("coverage report")
    assert "fail-under" not in script
    # No way to make a failing step pass.
    assert "|| true" not in CI_TEXT
    assert "continue-on-error" not in CI_TEXT


def test_the_parts_measure_coverage_with_a_database() -> None:
    script = _script("backend-tests")

    assert "uv sync --locked" in script
    assert "uv run pytest --cov" in script
    assert script.index("poe test-up") < script.index("uv run pytest")
    # Nothing is left out by marker, name or path.
    (pytest_line,) = [line for line in script.splitlines() if "pytest" in line]
    assert pytest_line == "uv run pytest --cov --cov-report= --cov-fail-under=0"


def test_a_failed_part_fails_the_backend_job() -> None:
    """GitHub skips a job whose need has failed, and a skipped check does not
    stop a merge. So the job always runs, and its first step asks."""
    job = JOBS["backend"]
    first = _steps("backend")[0]

    assert job["needs"] == "backend-tests"
    assert job["if"] == "always()"
    assert first["env"] == {"RESULT": "${{ needs.backend-tests.result }}"}
    assert first["run"] == 'test "$RESULT" = success'


def test_hygiene_job_runs_the_secret_scan_on_all_files() -> None:
    script = _script("hygiene")
    skipped = set(JOBS["hygiene"]["env"]["SKIP"].split(","))

    assert "pre-commit run --all-files" in script
    assert "detect-secrets" not in skipped
    assert "forbid-secret-files" not in skipped
    # Whatever is skipped here must run in another job instead.
    assert skipped == {
        "ruff-check",
        "ruff-format",
        "mypy",
        "frontend-lint",
        "frontend-typecheck",
    }


def test_frontend_job_installs_from_the_lockfile_and_runs_every_check() -> None:
    script = _script("frontend")

    for command in ("npm ci", "npm run lint", "npm test", "npm run build"):
        assert command in script
    assert "npm install" not in script


def test_arm64_job_builds_on_arm64_without_publishing() -> None:
    job = JOBS["arm64-build"]
    script = _script("arm64-build")

    assert job["runs-on"] == "ubuntu-24.04-arm"
    assert "docker buildx build --platform linux/arm64" in script
    assert script.count("aarch64") == 2
    assert "--push" not in script
    # Both images that are built for production.
    assert "--tag codesage_backend:ci backend" in script
    assert "--tag codesage_caddy:ci frontend" in script
    assert "--read-only --cap-drop ALL" in script


# --- The coverage gate ---------------------------------------------------------


def test_coverage_gate_is_at_least_80_percent_with_branches() -> None:
    pyproject = tomllib.loads(
        (REPO_ROOT / "backend" / "pyproject.toml").read_text(encoding="utf-8")
    )
    coverage = pyproject["tool"]["coverage"]
    test_cov = pyproject["tool"]["poe"]["tasks"]["test-cov"]["cmd"]

    assert coverage["report"]["fail_under"] >= 80
    assert coverage["run"]["branch"] is True
    # Only our own package counts; tests and libraries would inflate it.
    assert coverage["run"]["source_pkgs"] == ["app"]
    assert "omit" not in coverage["run"]
    assert "--cov" in test_cov
    assert "--no-cov" not in test_cov
    assert "--cov-fail-under" not in test_cov
