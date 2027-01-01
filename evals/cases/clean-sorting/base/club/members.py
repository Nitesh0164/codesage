"""The members of the club."""

import sqlite3


def names(db: sqlite3.Connection) -> list[str]:
    return [name for (name,) in db.execute("SELECT name FROM members")]
