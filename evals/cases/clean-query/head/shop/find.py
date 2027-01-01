"""Finds orders."""

import sqlite3


def count(db: sqlite3.Connection) -> int:
    (number,) = db.execute("SELECT count(*) FROM orders").fetchone()
    return number


def with_state(db: sqlite3.Connection, state: str) -> list[int]:
    rows = db.execute("SELECT id FROM orders WHERE state = ? ORDER BY id", (state,))
    return [order_id for (order_id,) in rows]
