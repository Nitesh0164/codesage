"""Splits the test suite into parts that CI runs side by side."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parents[1]


def files_of_part(part: str, files: list[str]) -> set[str]:
    """``part`` is "2/4": the second of four. Each file is in exactly one."""
    found = re.fullmatch(r"([1-9])/([1-9])", part)
    if found is None or int(found[1]) > int(found[2]):
        # Never silently run nothing, or everything.
        raise pytest.UsageError("CODESAGE_TEST_PART must look like 2/4")
    return set(sorted(files)[int(found[1]) - 1 :: int(found[2])])


def leave_out_other_parts(items: list[pytest.Item], part: str) -> list[pytest.Item]:
    """Remove the tests of other parts from ``items``; returns the removed ones.

    Counted over the files on disk, not over what was collected: otherwise a part
    would depend on how pytest was called.
    """
    mine = files_of_part(part, [path.name for path in TESTS_DIR.glob("test_*.py")])
    others = [item for item in items if item.path.name not in mine]
    items[:] = [item for item in items if item.path.name in mine]
    return others
