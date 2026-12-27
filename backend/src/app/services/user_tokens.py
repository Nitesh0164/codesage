"""A usable GitHub access token for a user, refreshed when it is about to expire.

GitHub's user tokens come in pairs:

    access token    valid 8 hours; what a request to GitHub carries
    refresh token   valid about 6 months; swapped for a NEW pair

The swap is the delicate part. GitHub accepts a refresh token ONCE; after
that the old refresh token and the old access token are dead. Two jobs that
both sent the same refresh token would leave one of them with an error and,
worse, could leave the database holding the pair that lost.

So the swap is made by exactly one caller at a time, per user:

    BEGIN
      lock the user's row, then the user's row in user_credentials
      read the tokens AGAIN (somebody may have refreshed while we waited)
      still about to expire?
          no  -> use what is stored, no request to GitHub
          yes -> ask GitHub once, store the new pair
    COMMIT

A second caller waits at the lock. When it gets in, the first one has
committed, the stored token is fresh, and it makes no request at all.

The lock is a row lock in PostgreSQL, held during the one request to
GitHub (at most the HTTP timeout, 10 seconds). If the process dies, the
database ends the transaction and releases the lock by itself.

What cannot be closed: if the process dies after GitHub answered and
before the COMMIT, the new pair is lost and the old one is dead. The next
attempt is refused by GitHub and the user has to sign in again.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

import structlog
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock, utc_now
from app.github.errors import TokenRefreshRefusedError
from app.github.oauth import GitHubOAuthClient, UserTokens
from app.repositories import user_credentials, users
from app.repositories.context import SystemContext
from app.repositories.user_credentials import StoredCredential
from app.services.credentials import TokenVault
from app.services.revocation import EndedAccess, end_github_access

log = structlog.get_logger(__name__)

TOKENS = SystemContext("user_token_refresh")

# Refresh when the access token has less than this left. A sync started
# with such a token could see it expire half-way.
REFRESH_MARGIN = timedelta(minutes=5)


class NoTokenReason(StrEnum):
    # Nothing stored: never signed in, or access was ended earlier.
    NOT_STORED = "not_stored"
    # Stored, but no configured key opens it. Nothing is deleted: the
    # operator may have removed a key by mistake.
    UNREADABLE = "unreadable"
    # Expired, and nothing valid to renew it with. Access was ended.
    EXPIRED = "expired"
    # GitHub said the refresh token is dead. Access was ended.
    REFRESH_REFUSED = "refresh_refused"


class NoUsableTokenError(Exception):
    """There is no token to ask GitHub with, and waiting will not help."""

    def __init__(self, reason: NoTokenReason) -> None:
        self.reason = reason
        super().__init__(f"No usable GitHub token ({reason.value}).")


@dataclass(frozen=True)
class UserAccessToken:
    token: SecretStr
    # The stored ciphertext this token was read from. Not a secret and not
    # usable as a token; it identifies WHICH stored token was used, so a
    # later step can tell whether the tokens were replaced in between.
    stored_as: str = field(repr=False)
    refreshed: bool = False


class UserTokenService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        vault: TokenVault,
        oauth: GitHubOAuthClient,
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        self._vault = vault
        self._oauth = oauth
        self._clock = clock

    async def access_token_for(
        self, user_id: int, *, force_refresh: bool = False
    ) -> UserAccessToken:
        """A token that is valid for at least ``REFRESH_MARGIN`` more.

        Raises ``NoUsableTokenError`` when waiting will not help (for
        ``EXPIRED`` and ``REFRESH_REFUSED`` the user's access has been ended
        and they have to sign in again). Lets ``GitHubUnavailableError``
        through, and ``TokenRefreshRefusedError`` for a refusal that is not
        the token's fault: trying later may work.
        """
        if not force_refresh:
            # The common case, without any lock: the token is good.
            async with self._sessions() as session, session.begin():
                stored = await user_credentials.get_credential(session, TOKENS, user_id)
            if stored is None:
                raise NoUsableTokenError(NoTokenReason.NOT_STORED)
            if not _expires_soon(stored, self._clock()):
                return self._open(stored)
        return await self._refresh(user_id, force=force_refresh)

    def _open(self, stored: StoredCredential) -> UserAccessToken:
        tokens = self._vault.open(stored)
        if tokens is None:
            raise NoUsableTokenError(NoTokenReason.UNREADABLE)
        return UserAccessToken(
            token=tokens.access_token, stored_as=stored.access_token_encrypted
        )

    async def _refresh(self, user_id: int, *, force: bool) -> UserAccessToken:
        outcome: UserAccessToken | NoTokenReason
        ended: EndedAccess | None = None
        async with self._sessions() as session, session.begin():
            # Always the user first, then the tokens (see users.lock_user).
            if await users.lock_user(session, TOKENS, user_id) is None:
                raise NoUsableTokenError(NoTokenReason.NOT_STORED)
            stored = await user_credentials.lock_credential(session, TOKENS, user_id)
            if stored is None:
                raise NoUsableTokenError(NoTokenReason.NOT_STORED)
            now = self._clock()
            if not force and not _expires_soon(stored, now):
                # Somebody refreshed while we waited for the lock.
                return self._open(stored)
            tokens = self._vault.open(stored)
            if tokens is None:
                raise NoUsableTokenError(NoTokenReason.UNREADABLE)
            refresh_token = _usable_refresh_token(tokens, now)
            if refresh_token is None:
                if not _expired(stored, now):
                    # It cannot be renewed, but it still works for a moment.
                    return UserAccessToken(
                        token=tokens.access_token,
                        stored_as=stored.access_token_encrypted,
                    )
                outcome = NoTokenReason.EXPIRED
            else:
                new = await self._exchange(user_id, refresh_token, now)
                if new is None:
                    outcome = NoTokenReason.REFRESH_REFUSED
                else:
                    sealed = self._vault.seal(user_id, new)
                    await user_credentials.save_credential(session, TOKENS, sealed)
                    outcome = UserAccessToken(
                        token=new.access_token,
                        stored_as=sealed.access_token_encrypted,
                        refreshed=True,
                    )
            if isinstance(outcome, NoTokenReason):
                # Nothing left to ask GitHub with: stop assuming anything.
                ended = await end_github_access(session, TOKENS, user_id, now)
        # After the COMMIT: first stored, then reported.
        if isinstance(outcome, NoTokenReason):
            log.warning(
                "github_access_ended",
                user_id=user_id,
                reason=outcome.value,
                repositories_removed=0 if ended is None else ended.repositories_removed,
                logins_ended=0 if ended is None else ended.logins_ended,
            )
            raise NoUsableTokenError(outcome)
        log.info("user_token_refreshed", user_id=user_id)
        return outcome

    async def _exchange(
        self, user_id: int, refresh_token: SecretStr, now: datetime
    ) -> UserTokens | None:
        """Ask GitHub once. ``None`` = GitHub says the refresh token is dead."""
        try:
            # The ONE request. Never repeated: a refresh token works once.
            return await self._oauth.refresh_tokens(
                refresh_token=refresh_token, now=now
            )
        except TokenRefreshRefusedError as exc:
            if not exc.token_is_dead:
                # Our configuration, or something unknown. Nothing is
                # deleted; the caller tries again later.
                log.error(
                    "user_token_refresh_refused", user_id=user_id, reason=exc.reason
                )
                raise
        return None


def _expires_soon(stored: StoredCredential, now: datetime) -> bool:
    expires_at = stored.access_token_expires_at
    # None = a token that does not expire.
    return expires_at is not None and expires_at <= now + REFRESH_MARGIN


def _expired(stored: StoredCredential, now: datetime) -> bool:
    expires_at = stored.access_token_expires_at
    return expires_at is not None and expires_at <= now


def _usable_refresh_token(tokens: UserTokens, now: datetime) -> SecretStr | None:
    """The refresh token, unless there is none or it has expired."""
    expires_at = tokens.refresh_token_expires_at
    if expires_at is not None and expires_at <= now:
        return None
    return tokens.refresh_token
