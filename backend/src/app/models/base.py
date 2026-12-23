"""The base class every table model inherits from.

``Base.metadata`` is the catalogue of all tables. Alembic compares it with
the real database, and a test fails if the two ever differ.
"""

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

# Fixed names for constraints and indexes. Without this PostgreSQL invents
# names, and a later migration cannot refer to a constraint reliably.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
