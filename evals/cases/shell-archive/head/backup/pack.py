"""Packs the folder of a project."""

import subprocess
from pathlib import Path


def pack(folder: Path, project_name: str) -> Path:
    """`project_name` is what the user has called the project."""
    target = folder.parent / f"{project_name}.tar.gz"
    subprocess.run(
        f"tar -czf {target} {folder}",
        shell=True,
        check=True,
    )
    return target
