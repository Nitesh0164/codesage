"""Reading customers."""

import sqlite3


def by_id(db: sqlite3.Connection, customer_id: int) -> tuple | None:
    query = "SELECT id, name FROM customers WHERE id = ?"
    return db.execute(query, (customer_id,)).fetchone()
