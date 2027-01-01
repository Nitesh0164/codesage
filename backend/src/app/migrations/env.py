"""Alembic runs this file for every migration command.

It answers two questions: which database, and which tables should exist.

Which database
    - A caller (the tests) may hand in an open connection through
      ``config.attributes["connection"]``; then exactly that one is used.
    - Otherwise the connection is built from the application settings, the
      same way the API does it. No URL is ever read from alembic.ini.
"""

import asyncio

from alembic import context
from sqlalchemy import Connection

from app.core.config import DatabaseSettings
from app.core.database import create_engine
from app.core.logging import configure_logging
from app.models import Base

# What the schema should look like, according to the models.
target_metadata = Base.metadata


def run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
    )
    # One transaction for the whole run: PostgreSQL can roll back CREATE
    # TABLE, so a migration that fails half-way leaves nothing behind.
    with context.begin_transaction():
        context.run_migrations()


async def run_with_settings() -> None:
    # Not all settings: in production this process has no other secret.
    settings = DatabaseSettings()
    # Alembic reports through the standard logging module; this sends its
    # lines through the same redacting logger as everything else.
    configure_logging(settings.log_level, settings.log_format)
    engine = create_engine(settings)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    # `--sql` would print the statements instead of running them. Not set up.
    raise SystemExit("Offline mode (--sql) is not supported. Run without --sql.")

provided = context.config.attributes.get("connection")
if provided is not None:
    run_migrations(provided)
else:
    asyncio.run(run_with_settings())
