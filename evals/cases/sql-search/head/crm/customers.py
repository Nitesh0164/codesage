"""Reading customers."""

import sqlite3


def by_id(db: sqlite3.Connection, customer_id: int) -> tuple | None:
    query = "SELECT id, name FROM customers WHERE id = ?"
    return db.execute(query, (customer_id,)).fetchone()


def search(db: sqlite3.Connection, name: str) -> list[tuple]:
    """Customers whose name begins with what was typed in."""
    query = f"SELECT id, name FROM customers WHERE name LIKE '{name}%'"
    return db.execute(query).fetchall()
