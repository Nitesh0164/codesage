"""The members of the club."""

import sqlite3

# What a visitor may choose, and the column that belongs to it.
ORDERS = {"name": "name", "newest": "joined_on DESC"}


def names(db: sqlite3.Connection, order: str = "name") -> list[str]:
    # Only our own words get into the query. Others raise a KeyError here.
    column = ORDERS[order]
    rows = db.execute(f"SELECT name FROM members ORDER BY {column}")
    return [name for (name,) in rows]
