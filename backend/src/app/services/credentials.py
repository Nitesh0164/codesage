"""The stored GitHub tokens of users: encrypt, read back, re-encrypt.

This is the only module that both holds the cipher and touches the
``user_credentials`` table. Tokens exist in the clear only inside these
functions, on their way to or from GitHub; the database sees ciphertext
(``app.auth.token_cipher``), and nothing here logs a token or a ciphertext.

Reading a user's token back is first needed for the access sync of Phase
2.3. ``load`` exists already so that "what was stored can be read again"
is tested where the storing is written.
"""

from dataclasses import dataclass

import structlog
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.token_cipher import TokenCipher, TokenPurpose, UnreadableTokenError
from app.core.config import Settings
from app.github.oauth import UserTokens
from app.repositories import user_credentials
from app.repositories.context import SystemContext
from app.repositories.user_credentials import StoredCredential

log = structlog.get_logger(__name__)

READ = SystemContext("user_token_read")
ROTATION = SystemContext("encryption_key_rotation")

# Rows per transaction while re-encrypting. Their locks are held only that long.
ROTATION_PAGE = 100


def encrypt_tokens(
    cipher: TokenCipher, user_id: int, tokens: UserTokens
) -> StoredCredential:
    """The row to store for this user. Each value is bound to the user and
    to its purpose, so it cannot be read back in any other place."""
    refresh = tokens.refresh_token
    return StoredCredential(
        user_id=user_id,
        access_token_encrypted=cipher.encrypt(
            tokens.access_token.get_secret_value(),
            user_id=user_id,
            purpose=TokenPurpose.ACCESS,
        ),
        access_token_expires_at=tokens.expires_at,
        refresh_token_encrypted=(
            None
            if refresh is None
            else cipher.encrypt(
                refresh.get_secret_value(),
                user_id=user_id,
                purpose=TokenPurpose.REFRESH,
            )
        ),
        # The database refuses an expiry time without a token.
        refresh_token_expires_at=(
            None if refresh is None else tokens.refresh_token_expires_at
        ),
    )


def decrypt_tokens(cipher: TokenCipher, stored: StoredCredential) -> UserTokens:
    """Raises ``UnreadableTokenError`` if either value cannot be read."""
    refresh = stored.refresh_token_encrypted
    return UserTokens(
        access_token=SecretStr(
            cipher.decrypt(
                stored.access_token_encrypted,
                user_id=stored.user_id,
                purpose=TokenPurpose.ACCESS,
            )
        ),
        expires_at=stored.access_token_expires_at,
        refresh_token=(
            None
            if refresh is None
            else SecretStr(
                cipher.decrypt(
                    refresh, user_id=stored.user_id, purpose=TokenPurpose.REFRESH
                )
            )
        ),
        refresh_token_expires_at=stored.refresh_token_expires_at,
    )


class TokenVault:
    """Seals and opens stored tokens for the services that need them.

    A thin wrapper, so that the cipher itself stays inside this module:
    other services hold a vault and never import ``app.auth.token_cipher``.
    """

    def __init__(self, cipher: TokenCipher) -> None:
        self._cipher = cipher

    def seal(self, user_id: int, tokens: UserTokens) -> StoredCredential:
        return encrypt_tokens(self._cipher, user_id, tokens)

    def open(self, stored: StoredCredential) -> UserTokens | None:
        """The tokens, or ``None`` if they cannot be read with any
        configured key (logged with the user's id, nothing else)."""
        tokens: UserTokens | None = None
        try:
            tokens = decrypt_tokens(self._cipher, stored)
        except UnreadableTokenError:
            log.error("user_tokens_unreadable", user_id=stored.user_id)
        return tokens


def build_token_vault(settings: Settings) -> TokenVault | None:
    """``None`` if no encryption key is configured."""
    keys = settings.encryption_keys()
    return TokenVault(TokenCipher(keys)) if keys else None


@dataclass(frozen=True)
class RotationReport:
    """Counts only. ``unreadable`` rows open with none of the configured keys."""

    checked: int = 0
    reencrypted: int = 0
    already_current: int = 0
    unreadable: int = 0


class UserCredentialService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        cipher: TokenCipher,
    ) -> None:
        self._sessions = session_factory
        self._cipher = cipher

    async def load(self, user_id: int) -> UserTokens | None:
        """The user's tokens, or ``None`` if none are stored or readable.

        Unreadable (the key was removed, the row was tampered with) is
        treated like "not stored": the user has to sign in again.
        """
        async with self._sessions() as session, session.begin():
            stored = await user_credentials.get_credential(session, READ, user_id)
        if stored is None:
            return None
        return TokenVault(self._cipher).open(stored)

    async def rotate(self) -> RotationReport:
        """Re-encrypt every row that the first key alone cannot open.

        Page by page, each page in its own transaction with its rows locked.
        Safe to run while the application is in use, to stop half-way and to
        run again: a row that is already current is left alone.
        """
        checked = reencrypted = current = unreadable = 0
        after = 0
        while True:
            async with self._sessions() as session, session.begin():
                page = await user_credentials.lock_credentials_after(
                    session, ROTATION, after, ROTATION_PAGE
                )
                for stored in page:
                    outcome = await self._rotate_one(session, stored)
                    reencrypted += outcome == "reencrypted"
                    current += outcome == "current"
                    unreadable += outcome == "unreadable"
            if not page:
                break
            checked += len(page)
            after = page[-1].user_id
        report = RotationReport(checked, reencrypted, current, unreadable)
        log.info(
            "encryption_keys_rotated",
            checked=report.checked,
            reencrypted=report.reencrypted,
            already_current=report.already_current,
            unreadable=report.unreadable,
        )
        return report

    async def _rotate_one(self, session: AsyncSession, stored: StoredCredential) -> str:
        cipher, user_id = self._cipher, stored.user_id
        access, refresh = stored.access_token_encrypted, stored.refresh_token_encrypted
        if cipher.is_current(access, user_id=user_id, purpose=TokenPurpose.ACCESS) and (
            refresh is None
            or cipher.is_current(refresh, user_id=user_id, purpose=TokenPurpose.REFRESH)
        ):
            return "current"
        try:
            new_access = cipher.reencrypt(
                access, user_id=user_id, purpose=TokenPurpose.ACCESS
            )
            new_refresh = (
                None
                if refresh is None
                else cipher.reencrypt(
                    refresh, user_id=user_id, purpose=TokenPurpose.REFRESH
                )
            )
        except UnreadableTokenError:
            # Left exactly as it is. Nothing is deleted by a rotation.
            return "unreadable"
        await user_credentials.replace_ciphertexts(
            session, ROTATION, user_id, new_access, new_refresh
        )
        return "reencrypted"
