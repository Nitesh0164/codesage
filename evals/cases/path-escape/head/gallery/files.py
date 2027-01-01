"""The uploaded pictures."""

from pathlib import Path

UPLOADS = Path("uploads")


def names() -> list[str]:
    return sorted(path.name for path in UPLOADS.iterdir())


def read_picture(name: str) -> bytes:
    """`name` comes from the address the browser asks for."""
    return (UPLOADS / name).read_bytes()
