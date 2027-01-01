"""The list of posts."""

import sqlite3


def titles(db: sqlite3.Connection) -> list[str]:
    rows = db.execute("SELECT title FROM posts ORDER BY id DESC")
    return [title for (title,) in rows]
