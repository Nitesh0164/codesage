"""Runs inside the sandbox: installs the downloaded wheels, then runs ONE test file.

    python -I /sandbox/run_tests.py <folder to import from> <test file> [--packages]

What pytest says goes to stderr. The report (JUnit XML) is the only thing on stdout: a
file would need a folder that both sides can write to.

The code under test runs as the same user as this program. It can write to stdout as
well, and it can change the report. Whoever reads it has to treat it as a claim.
"""

import os
import stat
import subprocess
import sys

SITE = "/work/site"
REPORT = "/work/report.xml"
WHEELS = "/wheels"
REQUIREMENTS = "/in/requirements.txt"
SETTINGS = "/sandbox/pytest.ini"
MAX_REPORT_BYTES = 256_000
# Codes that pytest does not use (it has 0 to 5).
PACKAGES_FAILED = 70
NO_REPORT = 71


def main(arguments: list[str]) -> int:
    root, test_file, *options = arguments
    if "--packages" in options and install() != 0:
        return PACKAGES_FAILED
    code = run_pytest(root, test_file)
    report = read_report()
    if report is None:
        return NO_REPORT
    sys.stdout.buffer.write(report)
    sys.stdout.buffer.flush()
    return code


def install() -> int:
    """There is no network here, so pip can only take what was downloaded."""
    temporary = os.path.join(os.path.dirname(SITE), "tmp")
    os.makedirs(temporary, exist_ok=True)
    command = [
        *(sys.executable, "-I", "-m", "pip", "install", "--isolated", "--no-input"),
        *("--no-index", "--find-links", WHEELS, "--only-binary=:all:"),
        *("--no-cache-dir", "--no-compile", "--disable-pip-version-check", "--quiet"),
        *("--target", SITE, "--requirement", REQUIREMENTS),
    ]
    return _run(command, {"TMPDIR": temporary})


def run_pytest(root: str, test_file: str) -> int:
    folder = os.path.dirname(test_file)
    command = [
        # -P: the current folder is not a place to import from.
        *(sys.executable, "-P", "-m", "pytest", "-q", "--tb=short"),
        *("-c", SETTINGS, "--rootdir", folder, "--confcutdir", folder),
        *("-p", "no:cacheprovider", "--import-mode=importlib"),
        *(f"--junitxml={REPORT}", test_file),
    ]
    extra = {
        "PYTHONPATH": os.pathsep.join([root, SITE]),
        # Plugins among the packages of the repository are not loaded.
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        # The same order of sets in every run.
        "PYTHONHASHSEED": "0",
    }
    return _run(command, extra)


def _run(command: list[str], extra: dict[str, str]) -> int:
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **extra}
    return subprocess.run(  # noqa: S603  (our own words)
        command,
        env=environment,
        cwd=os.path.dirname(SITE),
        stdin=subprocess.DEVNULL,
        stdout=sys.stderr.fileno(),
        check=False,
    ).returncode


def read_report() -> bytes | None:
    """None: there is none, or it is no normal file, or too long."""
    try:
        if not stat.S_ISREG(os.lstat(REPORT).st_mode):
            return None
        with open(REPORT, "rb") as file:
            report = file.read(MAX_REPORT_BYTES + 1)
    except OSError:
        return None
    return report if len(report) <= MAX_REPORT_BYTES else None


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
