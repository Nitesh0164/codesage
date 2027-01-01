"""Ask GitHub, now: does this user administer this repository?

What CodeSage has stored about a user's permissions (``repo_access``) may
be up to ``ACCESS_MAX_AGE_MINUTES`` old. That is fine for showing a list.
It is not enough for consent: whoever allows a repository's code to be
sent to OpenAI must be its administrator at that moment, not 40 minutes
ago. So before consent is given or withdrawn, GitHub is asked with the
user's own token, and only GitHub's answer becomes a ``LiveAdminProof``.

The question is one listing: the repositories of the installation that
this user can reach, with the user's permissions on each (the same request
the access sync sends). It is read page by page until the repository
shows up.

No database transaction is open while GitHub is asked. The caller checks
the stored permission before and again after.

Four answers
------------
``ADMIN``
    GitHub listed the repository with ``admin``. Comes with the proof.

``DENIED``
    GitHub ANSWERED, and the answer is no: the repository is listed
    without ``admin``, a complete listing does not contain it, GitHub
    refuses the installation to this user (403/404), rejects the user's
    token (401), or there is no token to ask with because the user's
    GitHub access has ended. Nothing may happen on the strength of the
    stored permission after this answer, ever.

``UNAVAILABLE``
    GitHub could NOT answer: timeout, network error, 5xx, an answer that
    cannot be read, or a rate limit. Nothing is known. The only answer
    after which a withdrawal may fall back on the stored permission.

``UNVERIFIABLE``
    The question could not be asked properly, and that is not GitHub
    being down: the listing needs more requests than one check may send,
    the stored token cannot be decrypted, or GitHub refused to renew the
    token for a reason that says nothing about the user. No fallback.

After ``DENIED`` the stored row is known to say too much. It is deleted on
the spot and a sync is requested, so the next request does not find the
stale ``admin`` again (and cannot fall back on it if GitHub happens to be
unreachable a second later).

A 401 for a token that was replaced meanwhile says nothing about the new
one (a refresh ran in between). The token is read again, and only if it
is still the same one does the 401 count.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

import structlog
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
from app.github.user_api import GitHubUserClient, RequestBudget, UserRepository
from app.repositories import repo_access, users
from app.repositories.consents import ConsentTarget
from app.repositories.context import (
    LiveAdminProof,
    SystemContext,
    issue_live_admin_proof,
)
from app.services.credentials import build_token_vault
from app.services.sessions import SignedInUser
from app.services.user_tokens import (
    NoTokenReason,
    NoUsableTokenError,
    UserAccessToken,
    UserTokenService,
)

log = structlog.get_logger(__name__)

CHECK = SystemContext("consent_admin_check")

# A person is waiting for the answer: one check may take this long in all.
MAX_SECONDS_PER_CHECK = 15.0

_RATE_LIMITED = "rate limited"


class Verdict(StrEnum):
    ADMIN = "admin"
    DENIED = "denied"
    UNAVAILABLE = "unavailable"
    UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True)
class AdminCheck:
    verdict: Verdict
    # One of our own fixed words, for the log and the audit log. Never
    # GitHub's text.
    reason: str
    proof: LiveAdminProof | None = None
    # What GitHub asked for after a rate limit.
    retry_after_seconds: int | None = None

    def __post_init__(self) -> None:
        # A proof exists exactly when GitHub said "admin". Checked where
        # the answer is made, so nothing later has to wonder what a "no"
        # with a proof, or a "yes" without one, would mean.
        if (self.proof is not None) is not (self.verdict is Verdict.ADMIN):
            raise ValueError("a proof goes with the verdict admin, and only with it")


def _denied(reason: str) -> AdminCheck:
    return AdminCheck(Verdict.DENIED, reason)


def _unverifiable(reason: str) -> AdminCheck:
    return AdminCheck(Verdict.UNVERIFIABLE, reason)


def _unavailable(error: GitHubUnavailableError) -> AdminCheck:
    if error.reason == _RATE_LIMITED:
        return AdminCheck(
            Verdict.UNAVAILABLE,
            "github_rate_limited",
            retry_after_seconds=error.retry_after_seconds,
        )
    return AdminCheck(Verdict.UNAVAILABLE, "github_unavailable")


class LiveAdminVerifier:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        tokens: UserTokenService,
        github: GitHubUserClient,
        *,
        max_requests: int,
        max_seconds: float = MAX_SECONDS_PER_CHECK,
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        self._tokens = tokens
        self._github = github
        self._max_requests = max_requests
        self._max_seconds = max_seconds
        self._clock = clock

    async def verify(
        self, user: SignedInUser, repository_id: int, target: ConsentTarget
    ) -> AdminCheck:
        """One check. Never raises for an expected failure.

        ``repository_id`` is CodeSage's id (for the log and the
        correction); ``target`` holds GitHub's ids, read from the user's
        own access a moment ago.
        """
        budget = RequestBudget(self._max_requests, self._max_seconds)
        check = await self._ask(user, target, budget)
        if check.verdict is Verdict.DENIED:
            await self._forget_stored_access(user, repository_id)
        # Ids and fixed words. No name, no token.
        log.info(
            "github_admin_check",
            user_id=user.user_id,
            repository_id=repository_id,
            verdict=check.verdict.value,
            reason=check.reason,
            requests=budget.used,
        )
        return check

    async def _ask(
        self, user: SignedInUser, target: ConsentTarget, budget: RequestBudget
    ) -> AdminCheck:
        rejected: UserAccessToken | None = None
        while True:
            try:
                token = await self._tokens.access_token_for(user.user_id)
            except NoUsableTokenError as exc:
                if exc.reason is NoTokenReason.UNREADABLE:
                    # The operator's problem (a missing key), not an answer.
                    return _unverifiable("token_unreadable")
                return _denied("no_token")
            except TokenRefreshRefusedError:
                return _unverifiable("refresh_refused")
            except GitHubUnavailableError as exc:
                return _unavailable(exc)
            if rejected is not None and token.stored_as == rejected.stored_as:
                # Still the token GitHub rejected: the 401 stands.
                return _denied("token_rejected")

            # The moment of the question, not of the answer: the proof is
            # as old as the oldest thing it rests on.
            asked_at = self._clock()
            try:
                found = await self._github.find_installation_repository(
                    token.token,
                    target.github_installation_id,
                    target.github_repository_id,
                    budget,
                )
            except UserTokenRejectedError:
                if rejected is not None:
                    return _denied("token_rejected")
                rejected = token
                continue
            except UserRequestRefusedError:
                return _denied("installation_refused")
            except ListingTooLargeError:
                return _unverifiable("listing_too_large")
            except GitHubUnavailableError as exc:
                return _unavailable(exc)
            return self._judge(user, target, found, asked_at)

    @staticmethod
    def _judge(
        user: SignedInUser,
        target: ConsentTarget,
        found: UserRepository | None,
        asked_at: datetime,
    ) -> AdminCheck:
        if found is None:
            return _denied("not_listed")
        proof = issue_live_admin_proof(
            user_id=user.user_id,
            github_repository_id=target.github_repository_id,
            github_installation_id=target.github_installation_id,
            # The strongest role GitHub reported. The issuer compares.
            answered=found.permission(),
            asked_at=asked_at,
        )
        if proof is None:
            return _denied("not_admin")
        return AdminCheck(Verdict.ADMIN, "admin", proof=proof)

    async def _forget_stored_access(
        self, user: SignedInUser, repository_id: int
    ) -> None:
        """GitHub said no: the stored row says too much. Delete it and let
        the next sync write what GitHub says then."""
        async with self._sessions() as session, session.begin():
            await repo_access.delete_repository_access(
                session, CHECK, user.user_id, repository_id
            )
            await users.request_access_sync(
                session, CHECK, user.github_user_id, self._clock()
            )


def build_live_admin_verifier(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    limits: RateLimits | None,
) -> LiveAdminVerifier | None:
    """The verifier, or ``None`` if a setting it needs is missing: client
    id, client secret, or a key to read the stored tokens with."""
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
    return LiveAdminVerifier(
        session_factory,
        UserTokenService(session_factory, vault, oauth),
        GitHubUserClient(limits=limits),
        max_requests=settings.consent_check_max_requests,
    )
