"""Lists in pages ("keyset" paging).

A page is asked for with a size and the id of the last row already seen.
The query fetches ONE ROW MORE than the page holds. If that extra row
comes back there is a next page; it is cut off and never shown.

Why not ``OFFSET``: with an offset, a row inserted or deleted between two
requests shifts everything after it, so rows are shown twice or skipped.
"Rows after id X" stays correct whatever changes in between, and the
database finds the start through the index instead of counting rows.
"""

from typing import TypeVar

MAX_PAGE_SIZE = 100

T = TypeVar("T")


def rows_to_fetch(limit: int) -> int:
    """How many rows to ask the database for, for a page of ``limit``."""
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValueError("limit is out of range")
    return limit + 1


def split_page(rows: list[T], limit: int) -> tuple[list[T], bool]:
    """The page, and whether more rows follow it."""
    return rows[:limit], len(rows) > limit
