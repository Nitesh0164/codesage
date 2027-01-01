"""The uploaded pictures."""

from pathlib import Path

UPLOADS = Path("uploads")


def names() -> list[str]:
    return sorted(path.name for path in UPLOADS.iterdir())
