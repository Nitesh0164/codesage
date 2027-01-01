"""Which git is installed."""

import shutil
import subprocess


def git_version() -> str | None:
    """None if there is no git."""
    program = shutil.which("git")
    if program is None:
        return None
    done = subprocess.run(
        [program, "--version"], capture_output=True, text=True, check=True, timeout=10
    )
    return done.stdout.strip()
