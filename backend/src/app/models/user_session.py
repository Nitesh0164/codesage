"""One row per sign-in of one browser: a login session.

The browser holds a random token in a cookie. This table holds only the
SHA-256 hash of it (32 bytes), so a copy of the database contains no usable
session.

A session is valid while all of these hold:

    revoked_at IS NULL         not signed out, not replaced, not over the limit
    expires_at   > now         at most a fixed time after sign-in
    last_seen_at > now - idle  used recently enough

Signing out sets ``revoked_at``; nothing is deleted at that moment. Rows are
removed some days after they ended (the worker's hourly clean-up), and with
their user (CASCADE).
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    LargeBinary,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class UserSession(Base):
    __tablename__ = "sessions"
    __table_args__ = (
        CheckConstraint("octet_length(token_sha256) = 32", name="token_sha256_length"),
        CheckConstraint("expires_at > created_at", name="expires_after_creation"),
        CheckConstraint("last_seen_at >= created_at", name="seen_after_creation"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # Unique: the lookup of every signed-in request goes through this index.
    token_sha256: Mapped[bytes] = mapped_column(LargeBinary, unique=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
