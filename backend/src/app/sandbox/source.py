"""The folder that the sandbox gets to see, and the only one.

Made from texts that were fetched one by one. It is never a checkout: no ``.git``, no
link (every file is written new, as a plain file), and nobody else's files. Whatever is
called like a secret is left out here again, whoever has selected it.

Names that are not plain are left out too. They come from a stranger, and this folder
may be on Windows, where ``con.py``, ``a:b`` and ``A.py`` next to ``a.py`` mean
something else than on Linux.
"""

import contextlib
import re
import shutil
import tempfile
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from app.review.diff import is_safe_path
from app.review.filters import is_secret_file

PREFIX = "codesage_sandbox_"
MAX_FILES = 2_000
MAX_BYTES = 20_000_000
MAX_PATH = 200

MAX_WHEELS = 200
MAX_WHEEL_BYTES = 300_000_000

# No dot at the beginning (.git, .env, .github) and none at the end.
_PLAIN = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.+@ -]*[A-Za-z0-9_+@-])?")
_WINDOWS = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", re.IGNORECASE)
_WHEEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+!-]{0,250}\.whl")


@dataclass(frozen=True)
class Folders:
    """All on this machine, in one folder that only this user can enter."""

    source: Path
    tests: Path
    input: Path
    # The only one that a container can write to, and only the first one.
    wheels: Path


@contextmanager
def folders(work_root: Path) -> Iterator[Folders]:
    """Gone afterwards, whatever happened. ``work_root`` has to be a place that Docker
    sees under the same name."""
    top = Path(tempfile.mkdtemp(prefix=PREFIX, dir=work_root)).resolve()
    try:
        made = Folders(top / "source", top / "tests", top / "input", top / "wheels")
        for folder in (made.source, made.tests, made.input, made.wheels):
            folder.mkdir()
            folder.chmod(0o755)
        # The user in the container is nobody on this machine. Nobody else gets here:
        # the folder above is closed.
        made.wheels.chmod(0o777)
        yield made
    finally:
        # What is left over is found by `remove_old_folders`.
        shutil.rmtree(top, ignore_errors=True)


def remove_old_folders(work_root: Path, *, older_than_seconds: float) -> int:
    """After a crash. Only folders with our name."""
    removed = 0
    limit = time.time() - older_than_seconds
    for folder in work_root.glob(f"{PREFIX}*"):
        with contextlib.suppress(OSError):
            if folder.is_symlink() or not folder.is_dir():
                continue
            if folder.stat().st_mtime < limit:
                shutil.rmtree(folder)
                removed += 1
    return removed


def write_source(folder: Path, files: Mapping[str, str]) -> int:
    """How many were left out. ``files``: text by path in the repository."""
    left_out = 0
    room = MAX_BYTES
    # As Windows compares them: every file, and every folder on the way to one.
    taken: set[str] = set()
    folders_made: set[str] = set()
    for number, path in enumerate(sorted(files)):
        content = files[path].encode("utf-8", "replace")
        parts = path.split("/")
        above = {"/".join(parts[:end]).casefold() for end in range(1, len(parts))}
        key = path.casefold()
        if (
            number >= MAX_FILES
            or not is_allowed(path)
            or len(content) > room
            or key in taken
            or key in folders_made
            or above & taken
        ):
            left_out += 1
            continue
        taken.add(key)
        folders_made |= above
        room -= len(content)
        write_file(folder, path, content)
    return left_out


def write_file(folder: Path, path: str, content: bytes) -> None:
    *above, name = path.split("/")
    for part in above:
        folder = folder / part
        folder.mkdir(exist_ok=True)
        # Readable for the user in the container, whatever the umask of the worker is.
        folder.chmod(0o755)
    target = folder / name
    # "x": never into something that is there already.
    with target.open("xb") as file:
        file.write(content)
    target.chmod(0o644)


def is_allowed(path: str) -> bool:
    return (
        is_safe_path(path)
        and len(path) <= MAX_PATH
        and not is_secret_file(path)
        and all(
            _PLAIN.fullmatch(part) and not _WINDOWS.fullmatch(part)
            for part in path.split("/")
        )
    )


def are_wheels(folder: Path) -> bool:
    """What the first container has left. Nothing else may be in there, and nothing is
    opened: only names and sizes are looked at."""
    found = list(folder.iterdir())
    return (
        len(found) <= MAX_WHEELS
        and all(
            _WHEEL.fullmatch(one.name) and not one.is_symlink() and one.is_file()
            for one in found
        )
        and sum(one.lstat().st_size for one in found) <= MAX_WHEEL_BYTES
    )
