"""The list of posts."""

import sqlite3


def titles(db: sqlite3.Connection) -> list[str]:
    rows = db.execute("SELECT title FROM posts ORDER BY id DESC")
    return [title for (title,) in rows]


def titles_with_author(db: sqlite3.Connection) -> list[tuple[str, str]]:
    posts = db.execute("SELECT title, author_id FROM posts ORDER BY id DESC")
    result = []
    for title, author_id in posts.fetchall():
        author = db.execute(
            "SELECT name FROM authors WHERE id = ?", (author_id,)
        ).fetchone()
        result.append((title, author[0]))
    return result
