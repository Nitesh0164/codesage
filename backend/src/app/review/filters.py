"""Which files of a pull request are reviewed, and whether it is small enough.

Decided by name, before anything of a file is fetched.

**Files with secrets come first and have no exception.** Not the content decides,
because then it would have been read already. A renamed file counts under both
names: its patch shows lines of the old one.

Python files only. Type stubs (``.pyi``) are left out: nothing in them runs, and
most are generated. Tests are reviewed like all other code.

**A pull request is reviewed as a whole or not at all.** If it is too large, the
answer says so. A review of the first half would look like one of everything.
"""

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, fields
from enum import StrEnum
from fnmatch import fnmatchcase

from app.review.diff import is_safe_path
from app.review.redaction import plain_letters, redact

# CLAUDE.md, "Privacy rules", and a few more of the same kind. Lower case.
_SECRET_NAMES = (
    ".env*",
    "*.env",
    "*.env.*",
    "*.pem",
    "*.pem.*",
    "*.key",
    "*.key.*",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    "secret.*",
    "secrets",
    "secrets.*",
    "credentials",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    ".netrc",
    ".pypirc",
    ".npmrc",
)
# Only for the file itself. A folder called `secrets_manager` is a library.
_SECRET_FILE_NAMES = ("*secrets*", "*credentials*")
_VENDORED = frozenset(
    {
        "vendor",
        "vendored",
        "_vendor",
        "third_party",
        "node_modules",
        "site-packages",
        "venv",
        ".venv",
    }
)
_GENERATED_DIRS = frozenset({"generated", "_generated", "__generated__"})
_GENERATED_NAMES = ("*_pb2.py", "*_pb2_grpc.py", "*_generated.py", "*.generated.py")
# A generator says so at the top.
_HEADER_LINES = 10
_HEADER_LINE_CHARS = 200


class Skip(StrEnum):
    """Why a file is not reviewed."""

    BAD_PATH = "bad_path"
    SENSITIVE_FILE = "sensitive_file"
    # The path is sent as well, and there is something like a key in it.
    KEY_IN_PATH = "key_in_path"
    NOT_PYTHON = "not_python"
    VENDORED = "vendored"
    MIGRATION = "migration"
    GENERATED = "generated"
    # It is gone. There is no line left to say something about.
    REMOVED = "removed"


def is_secret_file(path: str) -> bool:
    """Never read, never sent. Also true for everything in a folder with such a
    name (``.env.d/production``)."""
    # One spelling for what looks the same: other alphabets, accents, spaces.
    spelling = unicodedata.normalize("NFKD", plain_letters(path)).casefold()
    plain = "".join(
        char
        for char in spelling
        if not char.isspace() and not unicodedata.combining(char)
    )
    parts = [part.rstrip(".") for part in plain.split("/")]
    return any(
        fnmatchcase(part, pattern) for part in parts for pattern in _SECRET_NAMES
    ) or any(fnmatchcase(parts[-1], pattern) for pattern in _SECRET_FILE_NAMES)


def why_skipped(
    path: str, *, previous_path: str | None = None, removed: bool = False
) -> Skip | None:
    """None: it is reviewed."""
    names = (path,) if previous_path is None else (path, previous_path)
    if not all(is_safe_path(name) for name in names):
        return Skip.BAD_PATH
    if any(is_secret_file(name) for name in names):
        return Skip.SENSITIVE_FILE
    if any(redact(name).counts for name in names):
        return Skip.KEY_IN_PATH
    *folders, name = path.lower().split("/")
    if not name.endswith(".py"):
        return Skip.NOT_PYTHON
    if removed:
        return Skip.REMOVED
    if not _VENDORED.isdisjoint(folders):
        return Skip.VENDORED
    if "migrations" in folders or folders[-2:] == ["alembic", "versions"]:
        return Skip.MIGRATION
    if not _GENERATED_DIRS.isdisjoint(folders) or any(
        fnmatchcase(name, pattern) for pattern in _GENERATED_NAMES
    ):
        return Skip.GENERATED
    return None


def looks_generated(text: str) -> bool:
    """For a file whose name did not tell: does it say so at the top?"""
    for line in text.split("\n", _HEADER_LINES)[:_HEADER_LINES]:
        start = line[:_HEADER_LINE_CHARS].lower()
        if not start.lstrip().startswith("#"):
            continue
        if "@generated" in start or ("generated" in start and "do not edit" in start):
            return True
    return False


# --- The whole pull request -----------------------------------------------------------


@dataclass(frozen=True)
class PrLimits:
    """For the files that are reviewed. Those that are skipped cost nothing."""

    max_files: int
    max_changed_lines: int
    max_bytes: int

    def __post_init__(self) -> None:
        for limit in fields(self):
            value = getattr(self, limit.name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{limit.name} has to be a number above zero")


@dataclass(frozen=True)
class PullFile:
    path: str
    previous_path: str | None
    removed: bool
    # Added and removed lines, by GitHub's count.
    changed_lines: int
    # The size of its patch in UTF-8. 0 if GitHub shows none.
    patch_bytes: int

    def __post_init__(self) -> None:
        for value in (self.changed_lines, self.patch_bytes):
            if type(value) is not int or value < 0:
                raise ValueError("a size has to be a number, zero or above")


class Limit(StrEnum):
    FILES = "files"
    CHANGED_LINES = "changed_lines"
    BYTES = "bytes"


@dataclass(frozen=True)
class TooLarge:
    """Nothing is reviewed. The numbers are for the message to the author."""

    limit: Limit
    actual: int
    allowed: int


@dataclass(frozen=True)
class Selection:
    review: tuple[PullFile, ...]
    skipped: tuple[tuple[PullFile, Skip], ...]


def select_files(files: Sequence[PullFile], limits: PrLimits) -> Selection | TooLarge:
    """``files`` has to be the complete list, all pages of it."""
    review: list[PullFile] = []
    skipped: list[tuple[PullFile, Skip]] = []
    for file in files:
        reason = why_skipped(
            file.path, previous_path=file.previous_path, removed=file.removed
        )
        if reason is None:
            review.append(file)
        else:
            skipped.append((file, reason))
    for limit, actual, allowed in (
        (Limit.FILES, len(review), limits.max_files),
        (
            Limit.CHANGED_LINES,
            sum(file.changed_lines for file in review),
            limits.max_changed_lines,
        ),
        (Limit.BYTES, sum(file.patch_bytes for file in review), limits.max_bytes),
    ):
        if actual > allowed:
            return TooLarge(limit, actual, allowed)
    return Selection(tuple(review), tuple(skipped))
