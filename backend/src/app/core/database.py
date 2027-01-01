"""PostgreSQL connection: the async SQLAlchemy engine.

An *engine* owns a pool of database connections. Creating it opens no
connection; the first query does.
"""

from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import DatabaseSettings

# A transaction that is open and does nothing for this long is ended by
# PostgreSQL. Without it, one stuck process could hold a budget row, or keep the
# emergency stop waiting, for as long as it lives. No code waits for anything
# but the database while a transaction is open.
IDLE_IN_TRANSACTION_SECONDS = 60
# No statement takes this long, a wait for a lock included. If one does, the
# database is in trouble, and whoever asked is told.
COMMAND_TIMEOUT_SECONDS = 60


def create_engine(settings: DatabaseSettings) -> AsyncEngine:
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
        connect_args={
            "command_timeout": COMMAND_TIMEOUT_SECONDS,
            "server_settings": {
                "idle_in_transaction_session_timeout": (
                    f"{IDLE_IN_TRANSACTION_SECONDS}s"
                )
            },
        },
        # Keep SQL parameter values out of error messages and logs.
        hide_parameters=True,
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """A factory for sessions: one session = one unit of work.

    ``expire_on_commit=False``: objects stay readable after the commit. The
    default would reload them on the next attribute access, which an async
    session cannot do implicitly.
    """
    return async_sessionmaker(engine, expire_on_commit=False)


async def ping_database(engine: AsyncEngine) -> None:
    """Raise if the database does not answer a trivial query."""
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))
