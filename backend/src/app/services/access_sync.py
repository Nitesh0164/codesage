"""Access sync: copy "which repositories may this user see" from GitHub.

GitHub is the authority. CodeSage asks it with the user's own token and
keeps the answer in ``repo_access`` so that a page view costs one database
query instead of several requests to GitHub.

One sync of one user (``sync_user``)
------------------------------------
    1. note the start time
    2. get the user's access token (refreshed first if it is about to
       expire, see ``app.services.user_tokens``)
    3. ask GitHub: the user's installations, then the repositories of each
       installation CodeSage knows and that is active. No database
       transaction is open during these requests.
    4. ONE transaction: lock the user, check that nothing overtook this
       sync, replace the user's rows, store the start time as the new
       ``access_synced_at``.

Either the whole new list is stored or nothing changes. A listing that is
not complete (a page failed, the request budget ran out) stores nothing.

Fail closed
-----------
A row counts only while ``access_synced_at`` is younger than the maximum
age. If GitHub is down or a user's syncs keep failing, the rows are not
extended: they age out and the user sees nothing until a sync succeeds.
The stored time is the START of the sync, so the age is counted from the
moment GitHub was asked, not from the moment the answer was stored.

A late sync must not undo anything (step 4)
-------------------------------------------
While step 3 was talking to GitHub, things may have happened: the user
revoked the App, a newer sync finished, somebody signed in again. The
answer of step 3 is then old. Step 4 therefore stores it only if

    - the user still has stored tokens, and they are EXACTLY the tokens
      this sync used (a revocation deletes them; a sign-in or refresh
      replaces them), and
    - no sync that started later has already been stored.

Otherwise the result is thrown away ("stale"). Nothing is lost: whoever
overtook this sync either asked for a new one or was one.

The same check protects in the other direction. If GitHub answers 401 to
the token, access is ended only if that token is still the stored one. A
401 for a token that was replaced meanwhile says nothing about the new one.

Who is synced when (``dispatch``)
---------------------------------
The worker calls ``dispatch`` once a minute. It queues one job per user who
is due (see ``users.list_due_for_access_sync``): requested by a sign-in or
an installation event, or older than the sync interval. What is due is
decided by the database, so a lost queue loses no sync.

After a failure the user is not tried again before a waiting time has
passed. For a rate limit that time is what GitHub asks for.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

import structlog
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock, utc_now
from app.core.config import Settings
from app.github.errors import (
    GitHubUnavailableError,
    ListingTooLargeError,
    TokenRefreshRefusedError,
    UserRequestRefusedError,
    UserTokenRejectedError,
)
from app.github.oauth import GitHubOAuthClient
from app.github.rate_limit import RateLimits
from app.github.user_api import GitHubUserClient, RequestBudget
from app.repositories import installations, repo_access, user_credentials, users
from app.repositories.context import SystemContext
from app.repositories.repo_access import AccessGrant, EffectiveAccess, ReplaceResult
from app.repositories.users import AccessOverviewRow
from app.services.credentials import build_token_vault
from app.services.revocation import end_github_access
from app.services.user_tokens import (
    NoTokenReason,
    NoUsableTokenError,
    UserAccessToken,
    UserTokenService,
)

log = structlog.get_logger(__name__)

SYNC = SystemContext("access_sync")
DISPATCH = SystemContext("access_sync_dispatch")

# One sync may send this many requests and take this long. 40 requests of
# 100 items each cover several thousand repositories.
MAX_REQUESTS_PER_SYNC = 40
MAX_SECONDS_PER_SYNC = 90.0

# Waiting times after a failed attempt.
RETRY_AFTER_FAILURE = timedelta(minutes=2)
# For a rate limit GitHub names the time. It is kept within these bounds.
RATE_LIMIT_MIN_WAIT = timedelta(minutes=1)
RATE_LIMIT_DEFAULT_WAIT = timedelta(minutes=5)
RATE_LIMIT_MAX_WAIT = timedelta(hours=1)
# Nothing changes by itself in these cases; somebody has to act first.
RETRY_AFTER_DEAD_END = timedelta(minutes=30)

# Users queued per dispatch run (one run a minute). Bounds how many
# requests CodeSage sends to GitHub per minute, whatever the backlog.
DISPATCH_LIMIT = 100

_RATE_LIMITED = "rate limited"

Enqueue = Callable[[int], Awaitable[bool]]


class AccessSyncOutcome(StrEnum):
    SYNCED = "synced"
    # Overtaken by a revocation, a sign-in or a newer sync. Nothing stored.
    STALE = "stale"
    # No token to ask GitHub with (never stored, or unreadable).
    NO_TOKEN = "no_token"  # noqa: S105 - an outcome name
    # GitHub no longer accepts the user's tokens. Access was ended.
    ACCESS_ENDED = "access_ended"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    # More repositories than one sync may list.
    TOO_LARGE = "too_large"
    # A queued job found nothing to do: synced meanwhile, or a waiting time
    # after a failure is running, or the user is no longer signed in.
    NOT_DUE = "not_due"


@dataclass(frozen=True)
class DispatchReport:
    due: int
    queued: int
    expired_rows: int


@dataclass(frozen=True)
class UserAccessOverview:
    row: AccessOverviewRow
    # The moment the overview was made; ages are counted from it.
    now: datetime
    # Repositories the user may see right now, per permission.
    visible: dict[str, int]


@dataclass(frozen=True)
class _Listing:
    grants: list[AccessGrant]
    installations_seen: int
    installations_known: int
    installations_refused: int
    repositories_listed: int


class AccessSyncService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        tokens: UserTokenService,
        github: GitHubUserClient,
        *,
        interval: timedelta,
        max_age: timedelta,
        session_idle: timedelta,
        clock: Clock = utc_now,
        max_requests: int = MAX_REQUESTS_PER_SYNC,
        max_seconds: float = MAX_SECONDS_PER_SYNC,
    ) -> None:
        self._sessions = session_factory
        self.tokens = tokens
        self.github = github
        self._interval = interval
        self.max_age = max_age
        self._session_idle = session_idle
        self._clock = clock
        self._max_requests = max_requests
        self._max_seconds = max_seconds

    async def sync_if_due(self, user_id: int) -> AccessSyncOutcome:
        """What a queued job runs: a sync, but only if the user is still due.

        A job can be queued twice for one reason, or start long after it
        was queued. Without this check a second job would ask GitHub again
        right after a sync that failed, straight through the waiting time
        (which, after a rate limit, is the time GitHub asked for).
        """
        now = self._clock()
        async with self._sessions() as session, session.begin():
            due = await users.is_due_for_access_sync(
                session,
                SYNC,
                user_id,
                now=now,
                synced_before=now - self._interval,
                idle_since=now - self._session_idle,
            )
        if not due:
            log.info("access_sync_skipped", user_id=user_id, reason="not_due")
            return AccessSyncOutcome.NOT_DUE
        return await self.sync_user(user_id)

    async def sync_user(self, user_id: int) -> AccessSyncOutcome:
        """Run one sync of one user. Never raises for an expected failure.

        Does not ask whether the user is due: the ``access-check`` command
        calls this to sync on demand. Jobs call ``sync_if_due``.
        """
        started_at = self._clock()
        try:
            token = await self.tokens.access_token_for(user_id)
        except NoUsableTokenError as exc:
            return await self._no_token(user_id, exc.reason)
        except TokenRefreshRefusedError:
            # Logged where it happened. Not the user's fault; try later.
            return await self._failed(
                user_id, AccessSyncOutcome.UNAVAILABLE, "refresh refused"
            )
        except GitHubUnavailableError as exc:
            return await self._unavailable(user_id, exc)

        budget = RequestBudget(self._max_requests, self._max_seconds)
        try:
            listing = await self._list(token.token, budget)
        except UserTokenRejectedError:
            return await self._token_rejected(user_id, token)
        except ListingTooLargeError:
            return await self._failed(
                user_id,
                AccessSyncOutcome.TOO_LARGE,
                "request budget",
                wait=RETRY_AFTER_DEAD_END,
            )
        except UserRequestRefusedError as exc:
            return await self._failed(
                user_id, AccessSyncOutcome.UNAVAILABLE, f"HTTP {exc.status_code}"
            )
        except GitHubUnavailableError as exc:
            return await self._unavailable(user_id, exc)

        result = await self._store(user_id, token, listing.grants, started_at)
        if result is None:
            log.info("access_sync_stale", user_id=user_id)
            return AccessSyncOutcome.STALE
        # Ids and counts. No repository or account name.
        log.info(
            "access_synced",
            user_id=user_id,
            installations_seen=listing.installations_seen,
            installations_known=listing.installations_known,
            installations_refused=listing.installations_refused,
            repositories_listed=listing.repositories_listed,
            granted=result.granted,
            removed=result.removed,
            skipped=result.skipped,
            requests=budget.used,
        )
        return AccessSyncOutcome.SYNCED

    async def _list(self, access_token: SecretStr, budget: RequestBudget) -> _Listing:
        """Ask GitHub. Raises instead of returning an incomplete answer."""
        found = await self.github.list_installations(access_token, budget)
        # A suspended installation gives nobody access.
        usable = [item.id for item in found if item.suspended_at is None]
        async with self._sessions() as session, session.begin():
            known = await installations.active_installation_ids(session, SYNC, usable)
        grants: list[AccessGrant] = []
        refused = listed = 0
        for installation_id in sorted(known):
            try:
                repositories = await self.github.list_installation_repositories(
                    access_token, installation_id, budget
                )
            except UserRequestRefusedError:
                # GitHub no longer lets this user see the installation:
                # nothing is granted through it. The others still count.
                refused += 1
                continue
            listed += len(repositories)
            for repository in repositories:
                permission = repository.permission()
                if permission is not None:
                    grants.append(
                        AccessGrant(
                            github_installation_id=installation_id,
                            github_repository_id=repository.id,
                            permission=permission,
                        )
                    )
        return _Listing(
            grants=grants,
            installations_seen=len(found),
            installations_known=len(known),
            installations_refused=refused,
            repositories_listed=listed,
        )

    async def _store(
        self,
        user_id: int,
        token: UserAccessToken,
        grants: list[AccessGrant],
        started_at: datetime,
    ) -> ReplaceResult | None:
        """Step 4. ``None`` = this sync was overtaken; nothing was stored."""
        async with self._sessions() as session, session.begin():
            user = await users.lock_user(session, SYNC, user_id)
            if user is None:
                return None
            stored = await user_credentials.lock_credential(session, SYNC, user_id)
            if stored is None or stored.access_token_encrypted != token.stored_as:
                # Revoked (no tokens) or replaced (other tokens) meanwhile.
                return None
            if (
                user.access_synced_at is not None
                and user.access_synced_at >= started_at
            ):
                # A sync that started later is already stored.
                return None
            result = await repo_access.replace_user_access(
                session, SYNC, user_id, grants, started_at
            )
            await users.record_access_sync(session, SYNC, user_id, started_at)
            return result

    async def _token_rejected(
        self, user_id: int, token: UserAccessToken
    ) -> AccessSyncOutcome:
        """GitHub answered 401. End access, unless the token is an old one."""
        now = self._clock()
        async with self._sessions() as session, session.begin():
            user = await users.lock_user(session, SYNC, user_id)
            stored = (
                None
                if user is None
                else await user_credentials.lock_credential(session, SYNC, user_id)
            )
            if stored is None or stored.access_token_encrypted != token.stored_as:
                ended = None
            else:
                ended = await end_github_access(session, SYNC, user_id, now)
        if ended is None:
            log.info("access_sync_stale", user_id=user_id)
            return AccessSyncOutcome.STALE
        log.warning(
            "github_access_ended",
            user_id=user_id,
            reason="rejected_by_github",
            repositories_removed=ended.repositories_removed,
            logins_ended=ended.logins_ended,
        )
        return AccessSyncOutcome.ACCESS_ENDED

    async def _no_token(self, user_id: int, reason: NoTokenReason) -> AccessSyncOutcome:
        if reason in (NoTokenReason.EXPIRED, NoTokenReason.REFRESH_REFUSED):
            # Ended and logged by the token service.
            return AccessSyncOutcome.ACCESS_ENDED
        if reason is NoTokenReason.UNREADABLE:
            # Stays unreadable until an operator restores a key or the user
            # signs in again. The ordinary short wait, not the long one: a
            # sign-in stores readable tokens and must not wait half an hour
            # for its first sync.
            return await self._failed(user_id, AccessSyncOutcome.NO_TOKEN, reason.value)
        log.info("access_sync_skipped", user_id=user_id, reason=reason.value)
        return AccessSyncOutcome.NO_TOKEN

    async def _unavailable(
        self, user_id: int, error: GitHubUnavailableError
    ) -> AccessSyncOutcome:
        if error.reason != _RATE_LIMITED:
            # `reason` is one of our own fixed texts, never GitHub's words.
            return await self._failed(
                user_id, AccessSyncOutcome.UNAVAILABLE, error.reason
            )
        asked = error.retry_after_seconds
        wait = RATE_LIMIT_DEFAULT_WAIT
        if asked is not None:
            # What GitHub asks for, but never less than a minute (a zero
            # would hammer it) and never more than an hour.
            wait = min(
                max(timedelta(seconds=asked), RATE_LIMIT_MIN_WAIT),
                RATE_LIMIT_MAX_WAIT,
            )
        return await self._failed(
            user_id, AccessSyncOutcome.RATE_LIMITED, error.reason, wait=wait
        )

    async def _failed(
        self,
        user_id: int,
        outcome: AccessSyncOutcome,
        detail: str,
        *,
        wait: timedelta = RETRY_AFTER_FAILURE,
    ) -> AccessSyncOutcome:
        """Nothing was stored. Note when the next attempt may happen.

        The rows the user has are left as they are and keep ageing.
        """
        async with self._sessions() as session, session.begin():
            await users.defer_access_sync(session, SYNC, user_id, self._clock() + wait)
        log.warning(
            "access_sync_failed",
            user_id=user_id,
            result=outcome.value,
            detail=detail,
            retry_in_seconds=int(wait.total_seconds()),
        )
        return outcome

    async def dispatch(self, enqueue: Enqueue) -> DispatchReport:
        """Queue a job for every user who is due; drop rows that are too old."""
        now = self._clock()
        async with self._sessions() as session, session.begin():
            expired = await repo_access.delete_expired_access(
                session, DISPATCH, now - self.max_age
            )
            due = await users.list_due_for_access_sync(
                session,
                DISPATCH,
                now=now,
                synced_before=now - self._interval,
                idle_since=now - self._session_idle,
                limit=DISPATCH_LIMIT,
            )
        queued = 0
        for user_id in due:
            # False: a job for this user is already waiting or running.
            queued += await enqueue(user_id)
        if expired:
            log.info("expired_access_removed", rows=expired)
        return DispatchReport(due=len(due), queued=queued, expired_rows=expired)

    async def overview(self, limit: int = 20) -> list["UserAccessOverview"]:
        """For the ``access-check`` command: ids, times and counts only."""
        now = self._clock()
        async with self._sessions() as session, session.begin():
            rows = await users.list_access_overview(
                session,
                SYNC,
                now=now,
                idle_since=now - self._session_idle,
                limit=limit,
            )
            result = []
            for row in rows:
                visible = await repo_access.effective_access(
                    session, SYNC, row.user_id, now - self.max_age
                )
                counts: dict[str, int] = {}
                for item in visible:
                    counts[item.permission] = counts.get(item.permission, 0) + 1
                result.append(UserAccessOverview(row=row, now=now, visible=counts))
        return result

    async def effective_access(self, user_id: int) -> list[EffectiveAccess]:
        """What the user may see right now (fresh rows only)."""
        async with self._sessions() as session, session.begin():
            return await repo_access.effective_access(
                session, SYNC, user_id, self._clock() - self.max_age
            )


def build_access_sync(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    limits: RateLimits | None,
) -> AccessSyncService | None:
    """The sync service, or ``None`` if a setting it needs is missing:
    client id, client secret, or a key to read the stored tokens with."""
    vault = build_token_vault(settings)
    if (
        vault is None
        or settings.github_app_client_id is None
        or settings.github_app_client_secret is None
    ):
        return None
    oauth = GitHubOAuthClient(
        settings.github_app_client_id, settings.github_app_client_secret
    )
    return AccessSyncService(
        session_factory,
        UserTokenService(session_factory, vault, oauth),
        GitHubUserClient(limits=limits),
        interval=timedelta(minutes=settings.access_sync_interval_minutes),
        max_age=timedelta(minutes=settings.access_max_age_minutes),
        session_idle=timedelta(hours=settings.session_idle_hours),
    )
