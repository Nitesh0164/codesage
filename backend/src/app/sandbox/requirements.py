"""Which packages are downloaded for the tests of a repository.

The file is written by a stranger and pip understands a lot: addresses, paths, other
indexes, options for its own behaviour. So nothing of it is passed on. Each line is
read, and if it is exactly ``name==version`` (with extras or hashes, if it likes), a new
line is written from its parts. Everything else is left out and counted:

- what has no exact version: tomorrow it would be another one,
- addresses, paths, ``-e``, ``-r``, ``--index-url`` and every other option,
- conditions (``; python_version < "3.11"``).

A package that is missing because of that can only lead to a test that fails to import.
"""

import re
from dataclasses import dataclass

MAX_FILE_CHARS = 64_000
MAX_PACKAGES = 40
# What the image has. Another version of these could not run our test file.
PROVIDED = frozenset({"pytest", "pluggy", "iniconfig", "pip"})

# PEP 508 and 440, in plain letters only. `[0-9A-Za-z]` and not `\w`: that one also
# means the letters of every other alphabet.
_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?"
_PINNED = re.compile(
    rf"(?P<name>{_NAME})"
    rf"(?P<extras>\[ ?{_NAME}(?: ?, ?{_NAME}){{0,9}} ?\])?"
    r" ?== ?(?P<version>[0-9][0-9A-Za-z.!+_-]{0,63})"
    r"(?P<hashes>(?: --hash=sha256:[0-9a-f]{64}){0,100})"
)


@dataclass(frozen=True)
class Requirements:
    # Our own lines, one for each package.
    lines: tuple[str, ...]
    left_out: int

    @property
    def text(self) -> str:
        return "".join(f"{line}\n" for line in self.lines)


def read_requirements(text: str) -> Requirements:
    """A file that is too long counts as one line that was left out."""
    if len(text) > MAX_FILE_CHARS:
        return Requirements((), 1)
    found: dict[str, tuple[str, str]] = {}
    left_out = 0
    for line in _lines(text):
        match = _PINNED.fullmatch(line)
        if match is None:
            left_out += 1
            continue
        # PEP 503: for PyPI these are all the same name.
        name = re.sub(r"[-_.]+", "-", match["name"]).lower()
        if name in PROVIDED:
            continue
        if name in found or len(found) == MAX_PACKAGES:
            left_out += 1
            continue
        extras = (match["extras"] or "").replace(" ", "")
        found[name] = (f"{name}{extras}=={match['version']}", match["hashes"])
    # With one hash in the file pip wants one for every package.
    with_hashes = all(hashes for _, hashes in found.values())
    return Requirements(
        tuple(
            pinned + (hashes if with_hashes else "")
            for pinned, hashes in found.values()
        ),
        left_out,
    )


def _lines(text: str) -> list[str]:
    """Without comments and empty lines, and with one space where there were more."""
    joined = re.sub(r"\\\r?\n", " ", text)
    lines = [re.sub(r"(?:^|[ \t])#.*", "", line) for line in joined.split("\n")]
    # Not `split()`: that also takes signs for a space that pip does not.
    return [
        clean for line in lines if (clean := re.sub(r"[ \t\r]+", " ", line).strip(" "))
    ]
