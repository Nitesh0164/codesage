"""Finds orders."""

import sqlite3


def count(db: sqlite3.Connection) -> int:
    (number,) = db.execute("SELECT count(*) FROM orders").fetchone()
    return number
