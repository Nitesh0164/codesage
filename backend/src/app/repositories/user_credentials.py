"""Queries for the ``user_credentials`` table.

Only ciphertext passes through here. Encrypting and decrypting is done by
the service, with ``app.auth.token_cipher``; this module never sees a token
or a key.

Everything runs inside the caller's transaction: the functions never commit.
"""

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import UserCredential
from app.repositories.context import SystemContext


@dataclass(frozen=True)
class StoredCredential:
    """One user's row. The two ``*_encrypted`` values are Fernet ciphertext."""

    user_id: int
    access_token_encrypted: str = field(repr=False)
    access_token_expires_at: datetime | None
    refresh_token_encrypted: str | None = field(repr=False)
    refresh_token_expires_at: datetime | None


def _require(ctx: SystemContext) -> None:
    if not isinstance(ctx, SystemContext):
        raise TypeError("a SystemContext is required")


def _from_row(row: UserCredential) -> StoredCredential:
    return StoredCredential(
        user_id=row.user_id,
        access_token_encrypted=row.access_token_encrypted,
        access_token_expires_at=row.access_token_expires_at,
        refresh_token_encrypted=row.refresh_token_encrypted,
        refresh_token_expires_at=row.refresh_token_expires_at,
    )


async def save_credential(
    session: AsyncSession, ctx: SystemContext, credential: StoredCredential
) -> None:
    """Store the user's tokens, replacing what was stored before."""
    _require(ctx)
    values = {
        "access_token_encrypted": credential.access_token_encrypted,
        "access_token_expires_at": credential.access_token_expires_at,
        "refresh_token_encrypted": credential.refresh_token_encrypted,
        "refresh_token_expires_at": credential.refresh_token_expires_at,
    }
    await session.execute(
        insert(UserCredential)
        .values(user_id=credential.user_id, **values)
        .on_conflict_do_update(
            index_elements=[UserCredential.user_id],
            set_={**values, "updated_at": func.now()},
        )
    )


async def get_credential(
    session: AsyncSession, ctx: SystemContext, user_id: int
) -> StoredCredential | None:
    _require(ctx)
    row = (
        await session.execute(
            select(UserCredential).where(UserCredential.user_id == user_id)
        )
    ).scalar_one_or_none()
    return None if row is None else _from_row(row)


async def lock_credential(
    session: AsyncSession, ctx: SystemContext, user_id: int
) -> StoredCredential | None:
    """The user's row, locked until the transaction ends.

    For a token refresh: whoever holds this lock is the only one who may
    exchange the stored refresh token, which GitHub accepts exactly once.
    The caller locks the user's row first (``users.lock_user``).
    """
    _require(ctx)
    row = (
        await session.execute(
            select(UserCredential)
            .where(UserCredential.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    return None if row is None else _from_row(row)


async def delete_credential(
    session: AsyncSession, ctx: SystemContext, user_id: int
) -> bool:
    """Forget the user's tokens. True if there were any."""
    _require(ctx)
    result = await session.execute(
        delete(UserCredential)
        .where(UserCredential.user_id == user_id)
        .returning(UserCredential.user_id)
    )
    return result.scalar_one_or_none() is not None


async def lock_credentials_after(
    session: AsyncSession, ctx: SystemContext, after_user_id: int, limit: int
) -> list[StoredCredential]:
    """The next ``limit`` rows in user-id order, locked until the commit.

    For key rotation, which walks the table in pages. The lock
    (``FOR UPDATE``) keeps a sign-in from storing new tokens for one of
    these users between "read" and "write back".
    """
    _require(ctx)
    rows = (
        await session.execute(
            select(UserCredential)
            .where(UserCredential.user_id > after_user_id)
            .order_by(UserCredential.user_id)
            .limit(limit)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars()
    return [_from_row(row) for row in rows]


async def replace_ciphertexts(
    session: AsyncSession,
    ctx: SystemContext,
    user_id: int,
    access_token_encrypted: str,
    refresh_token_encrypted: str | None,
) -> None:
    """Write re-encrypted values back. The expiry times do not change."""
    _require(ctx)
    await session.execute(
        update(UserCredential)
        .where(UserCredential.user_id == user_id)
        .values(
            access_token_encrypted=access_token_encrypted,
            refresh_token_encrypted=refresh_token_encrypted,
            updated_at=func.now(),
        )
    )
