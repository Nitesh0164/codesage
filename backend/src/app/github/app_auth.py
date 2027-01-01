"""Authenticate as the GitHub App: installation id in, installation token out.

    get_installation_token(installation_id, scope)
        1. Redis: is there a token for exactly this installation and scope
           that is still valid for a while?            -> return it
        2. note the installation's invalidation epoch
        3. sign a fresh App JWT with the private key
        4. GitHub: exchange the JWT for an installation token
        5. Redis: store it until shortly before it expires, unless the
           installation's tokens were invalidated since step 2
        6. return it

This class is the only way the rest of CodeSage obtains a GitHub credential.
"""

import structlog
from redis.asyncio import Redis

from app.core.clock import Clock, utc_now
from app.core.config import Settings
from app.github.app_jwt import create_app_jwt
from app.github.app_key import AppPrivateKey, load_app_private_key
from app.github.client import GitHubAppClient
from app.github.rate_limit import RateLimits
from app.github.token_cache import InstallationTokenCache
from app.github.tokens import UNRESTRICTED, InstallationToken, TokenScope

log = structlog.get_logger(__name__)


class GitHubAppAuth:
    def __init__(
        self,
        *,
        client_id: str,
        private_key: AppPrivateKey,
        cache: InstallationTokenCache,
        client: GitHubAppClient,
        clock: Clock = utc_now,
    ) -> None:
        self._client_id = client_id
        self._private_key = private_key
        self._cache = cache
        self._client = client
        # Injected so tests can move time forward without waiting.
        self._clock = clock

    @property
    def client(self) -> GitHubAppClient:
        return self._client

    def create_jwt(self) -> str:
        """A fresh App JWT. Valid for nine minutes; never stored."""
        return create_app_jwt(self._private_key, self._client_id, self._clock())

    async def get_installation_token(
        self, installation_id: int, scope: TokenScope = UNRESTRICTED
    ) -> InstallationToken:
        """Return a usable token for this installation and exactly this scope."""
        if type(installation_id) is not int or installation_id <= 0:
            raise ValueError("installation_id must be a positive integer")

        now = self._clock()
        cached = await self._cache.get(installation_id, scope, now)
        if cached is not None:
            log.debug("installation_token_cache_hit", installation_id=installation_id)
            return cached

        # Read before the request to GitHub. If a webhook invalidates the
        # installation's tokens while that request is under way, the token
        # is still returned to this caller but not cached for others.
        epoch = await self._cache.epoch(installation_id)
        token = await self._client.create_installation_token(
            self.create_jwt(), installation_id, scope, now
        )
        stored = await self._cache.set(token, now, epoch)
        # Ids, counts and durations only. Never the token, never the JWT.
        log.info(
            "installation_token_issued",
            installation_id=installation_id,
            restricted=not scope.is_unrestricted,
            repository_count=(
                None if scope.repository_ids is None else len(scope.repository_ids)
            ),
            expires_in_seconds=int(token.remaining(now).total_seconds()),
            cached=stored,
        )
        return token

    async def invalidate_installation(self, installation_id: int) -> int:
        """Forget every cached token of an installation (all scopes)."""
        deleted = await self._cache.delete_installation(installation_id)
        log.info(
            "installation_tokens_invalidated",
            installation_id=installation_id,
            deleted=deleted,
        )
        return deleted


def build_github_app_auth(
    settings: Settings, redis: Redis, *, limits: RateLimits | None = None
) -> GitHubAppAuth | None:
    """Create the service from the settings, or ``None`` if not configured.

    Loads and validates the private key, so a bad key stops the app at
    startup instead of on the first webhook.

    ``limits``: the one memory of this process. A command without one can do without.
    """
    if (
        settings.github_app_client_id is None
        or settings.github_app_private_key_path is None
    ):
        return None
    return GitHubAppAuth(
        client_id=settings.github_app_client_id,
        private_key=load_app_private_key(settings.github_app_private_key_path),
        cache=InstallationTokenCache(redis),
        client=GitHubAppClient(limits=limits),
    )
