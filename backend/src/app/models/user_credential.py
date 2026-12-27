"""The GitHub tokens of one user, encrypted. At most one row per user.

Both token columns hold Fernet ciphertext (see ``app.auth.token_cipher``),
never a token. The encryption key is not in the database.

    access token    valid 8 hours; what a request to GitHub carries
    refresh token   valid about 6 months; exchanged for a new pair

The expiry times are not secret and are stored in the clear, so "which
tokens are about to expire" is a plain query.

Deleting a user deletes this row (CASCADE): tokens never outlive their user.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class UserCredential(Base):
    __tablename__ = "user_credentials"
    __table_args__ = (
        # An expiry time without a refresh token would be a leftover.
        CheckConstraint(
            "refresh_token_expires_at IS NULL OR refresh_token_encrypted IS NOT NULL",
            name="refresh_expiry_needs_token",
        ),
    )

    # The user's id is the primary key: one row per user, enforced.
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    access_token_encrypted: Mapped[str] = mapped_column(Text)
    # NULL = GitHub issued a token that does not expire.
    access_token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text)
    refresh_token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), onupdate=text("now()")
    )
