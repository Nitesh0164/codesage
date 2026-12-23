"""PostgreSQL connection: the async SQLAlchemy engine.

An *engine* owns a pool of database connections. Creating it opens no
connection; the first query does.
"""

from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import Settings


def create_engine(settings: Settings) -> AsyncEngine:
    # URL.create takes the parts separately, so a password with special
    # characters needs no escaping, and printing the URL shows `***`.
    url = URL.create(
        drivername="postgresql+asyncpg",
        username=settings.postgres_user,
        password=settings.postgres_password.get_secret_value(),
        host=settings.postgres_host,
        port=settings.postgres_port,
        database=settings.postgres_db,
    )
    return create_async_engine(
        url,
        # Test a pooled connection before using it, so a database restart
        # does not surface as a failed request.
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        # Keep SQL parameter values out of error messages and logs.
        hide_parameters=True,
    )


async def ping_database(engine: AsyncEngine) -> None:
    """Raise if the database does not answer a trivial query."""
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))
