"""Consent to AI reviews: what is asked, who agreed, and who may say so.

Reviews send changed code to OpenAI's API. That is allowed only for a
repository whose administrator accepted the consent text, and only while
that consent counts (see ``app.repositories.consents``).

``ConsentService`` knows which text is the current one. It is chosen once,
at start-up, from ``CONSENT_TEXT_VERSION``; no request can change it.

``RepositoryConsentService`` gives and withdraws consent for one repository.

Giving consent (``give``)
-------------------------
    1. transaction: the user's STORED permission must be ``admin`` and
       fresh. Anything else is "not found", and GitHub is not asked. Read
       GitHub's ids of the repository and its installation.
    2. the accepted version must be exactly the current one.
    3. NO transaction open: ask GitHub whether the user administers the
       repository right now (``app.services.admin_check``).
    4. transaction: the stored permission again, then record the consent
       with GitHub's answer as proof. The data layer compares the proof
       with the database under a lock and refuses one that is stale.

There is no way to give consent without step 3 succeeding.

Withdrawing (``withdraw``)
--------------------------
The same four steps. One difference, in step 3:

    GitHub says yes        -> withdraw, with the proof
    GitHub says no         -> not found. Never anything else.
    GitHub cannot answer   -> withdraw on the fresh stored permission, and
                              record that in the audit log (same
                              transaction as the withdrawal)

Why the fallback exists for withdrawing and not for giving: withdrawing
only ever STOPS code from being sent. If GitHub is down or the user's
token is rate limited, "wait an hour before you can stop this" is the
worse failure. Giving consent with an unconfirmed permission could send
code that nobody with the right to decide agreed to send.

Answers
-------
    not visible / not admin / GitHub says no    NotFoundError (404)
    another text version                        ConsentTextMismatchError (409)
    the repository is changing right now,
    or GitHub's answer is no longer usable      ConflictError (409), try again
    GitHub cannot answer (giving)               ServiceUnavailableError (503)
    this process shows a text that is not
    in force (giving)                           ConsentTextNotInForceError (503)
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.permissions import Permission, allows
from app.core.clock import Clock, utc_now
from app.core.consent_text import ConsentText, text_for
from app.core.errors import (
    ConflictError,
    ConsentRequiredError,
    ConsentTextMismatchError,
    ConsentTextNotInForceError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.repositories import consents, reviews
from app.repositories.consents import (
    ActiveConsent,
    ConsentBusyError,
    ConsentTarget,
    StaleProofError,
    TextNotInForceError,
)
from app.repositories.context import RepoGrant
from app.services.admin_check import AdminCheck, LiveAdminVerifier, Verdict
from app.services.repo_authz import RepoAuthorizer
from app.services.sessions import SignedInUser

__all__ = [
    "ConsentService",
    "ConsentState",
    "ConsentText",
    "RepositoryConsentService",
    "RequestRecord",
]

log = structlog.get_logger(__name__)

_BUSY = "The repository is being changed right now. Try again."
_ASK_AGAIN = "The repository changed while GitHub was being asked. Try again."
_NOT_CONFIRMED = "GitHub could not confirm your permission right now. Try again later."


class ConsentService:
    def __init__(self, *, text_version: str) -> None:
        # Raises for a version that is not registered: no text, no service.
        self._text = text_for(text_version)

    @property
    def current_version(self) -> str:
        """The only version for which a consent counts."""
        return self._text.version

    def current_text(self) -> ConsentText:
        """What an administrator is asked to accept today."""
        return self._text


@dataclass(frozen=True)
class ConsentState:
    """What a user who may see the repository is told about its consent."""

    repository_id: int
    # True = a consent exists that counts today, for the current text.
    active: bool
    current_text_version: str
    granted_at: datetime | None
    # Whether the consent was given by the user who is asking. Who else
    # gave it is not told.
    granted_by_you: bool
    # Whether reviews may run: switched on AND ``active``. The answer of
    # the one gate (``app.repositories.reviews``), not the stored switch.
    reviews_enabled: bool
    # Whether the user's stored permission is admin. Giving and
    # withdrawing also need GitHub to confirm it at that moment.
    can_change: bool


@dataclass(frozen=True)
class RequestRecord:
    """What the audit log stores about a request: fixed names and an id,
    taken from the route, never from what the caller typed."""

    method: str
    route: str
    request_id: str


class RepositoryConsentService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        texts: ConsentService,
        max_age: timedelta,
        verifier: LiveAdminVerifier | None,
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        self._texts = texts
        # None = GitHub sign-in is not configured: nobody can be verified.
        self._verifier = verifier
        self._clock = clock
        self._authorizer = RepoAuthorizer(max_age=max_age, clock=clock)

    async def state_for(self, user: SignedInUser, repository_id: int) -> ConsentState:
        """Whether the repository has consent. For anybody who may see it."""
        async with self._sessions() as session, session.begin():
            grant = await self._authorizer.require_repo_access(
                session, user, repository_id, Permission.READ
            )
            return await self._state(session, grant)

    async def give(
        self, user: SignedInUser, repository_id: int, *, accepted_version: str
    ) -> ConsentState:
        """The user accepts the consent text for this repository."""
        target, _ = await self._target(user, repository_id)
        # Exactly the current one. No trimming, no "close enough": the
        # record says which words were agreed to.
        if accepted_version != self._texts.current_version:
            raise ConsentTextMismatchError()
        check = await self._ask_github(user, repository_id, target)
        if check.verdict is not Verdict.ADMIN or check.proof is None:
            raise self._refusal(check)

        now = self._clock()
        async with self._sessions() as session, session.begin():
            grant = await self._authorizer.require_repo_access(
                session, user, repository_id, Permission.ADMIN
            )
            try:
                consent = await consents.record_consent(
                    session,
                    grant,
                    version=self._texts.current_version,
                    proof=check.proof,
                    now=now,
                )
            except ConsentBusyError:
                raise ConflictError(_BUSY) from None
            except StaleProofError:
                raise ConflictError(_ASK_AGAIN) from None
            except TextNotInForceError:
                log.error(
                    "consent_text_not_in_force",
                    text_version=self._texts.current_version,
                )
                raise ConsentTextNotInForceError() from None
            if consent is None:
                raise NotFoundError()
            state = await self._state(session, grant)
        log.info(
            "consent_given",
            user_id=user.user_id,
            repository_id=repository_id,
            consent_id=consent.consent_id,
            text_version=consent.consent_text_version,
        )
        return state

    async def withdraw(
        self, user: SignedInUser, repository_id: int, *, request: RequestRecord
    ) -> ConsentState:
        """The user withdraws the repository's consent."""
        target, state = await self._target(user, repository_id)
        if not target.has_open_consent:
            # Nothing to end: GitHub is not asked, nothing is written.
            return state
        check = await self._ask_github(user, repository_id, target)
        confirmed = check.verdict is Verdict.ADMIN and check.proof is not None
        if not confirmed and check.verdict is not Verdict.UNAVAILABLE:
            # GitHub said no, or the question could not be asked for a
            # reason that is not GitHub being down. No fallback.
            raise self._refusal(check)

        now = self._clock()
        async with self._sessions() as session, session.begin():
            # Fresh stored admin, in this transaction. Also the fallback's
            # only basis.
            grant = await self._authorizer.require_repo_access(
                session, user, repository_id, Permission.ADMIN
            )
            if check.proof is not None:
                try:
                    ended = await consents.withdraw_consent(
                        session, grant, proof=check.proof, now=now
                    )
                except StaleProofError:
                    raise ConflictError(_ASK_AGAIN) from None
                except ConsentBusyError:
                    raise ConflictError(_BUSY) from None
            else:
                # Reached only with the verdict UNAVAILABLE (see above).
                try:
                    ended = await consents.withdraw_consent_unverified(
                        session,
                        grant,
                        reason=check.reason,
                        method=request.method,
                        route=request.route,
                        request_id=request.request_id,
                        now=now,
                    )
                except ConsentBusyError:
                    raise ConflictError(_BUSY) from None
            state = await self._state(session, grant)
        log.info(
            "consent_withdrawn",
            user_id=user.user_id,
            repository_id=repository_id,
            ended=ended,
            verified_with_github=confirmed,
            reason=check.reason,
        )
        return state

    async def enable_reviews(
        self, user: SignedInUser, repository_id: int
    ) -> ConsentState:
        """The user switches the reviews of this repository on.

        The same three steps as giving consent: stored admin, GitHub's
        yes, stored admin again and the write. Plus one condition: the
        repository has a consent for the current text.
        """
        target, state = await self._target(user, repository_id)
        if not state.active:
            # Before GitHub is asked: no consent, nothing to verify for.
            raise ConsentRequiredError()
        if state.reviews_enabled:
            # Already on: nothing to change, nobody to ask.
            return state
        check = await self._ask_github(user, repository_id, target)
        if check.verdict is not Verdict.ADMIN or check.proof is None:
            raise self._refusal(check)

        now = self._clock()
        async with self._sessions() as session, session.begin():
            grant = await self._authorizer.require_repo_access(
                session, user, repository_id, Permission.ADMIN
            )
            try:
                switched_on = await reviews.enable_reviews(
                    session,
                    grant,
                    proof=check.proof,
                    current_version=self._texts.current_version,
                    now=now,
                )
            except ConsentBusyError:
                raise ConflictError(_BUSY) from None
            except StaleProofError:
                # Also: the consent ended, or somebody switched the reviews
                # off, after GitHub was asked. This request is older than
                # that decision and must not undo it.
                raise ConflictError(_ASK_AGAIN) from None
            if switched_on is None:
                raise NotFoundError()
            if not switched_on:
                raise ConsentRequiredError()
            state = await self._state(session, grant)
        log.info("reviews_enabled", user_id=user.user_id, repository_id=repository_id)
        return state

    async def disable_reviews(
        self, user: SignedInUser, repository_id: int
    ) -> ConsentState:
        """The user switches the reviews of this repository off.

        Stored admin is enough and GitHub is not asked: switching off only
        ever stops processing, and it must work while GitHub is down.
        """
        now = self._clock()
        async with self._sessions() as session, session.begin():
            grant = await self._authorizer.require_repo_access(
                session, user, repository_id, Permission.ADMIN
            )
            try:
                await reviews.disable_reviews(session, grant, now=now)
            except ConsentBusyError:
                raise ConflictError(_BUSY) from None
            state = await self._state(session, grant)
        log.info("reviews_disabled", user_id=user.user_id, repository_id=repository_id)
        return state

    async def _target(
        self, user: SignedInUser, repository_id: int
    ) -> tuple[ConsentTarget, ConsentState]:
        """Step 1: stored admin, or "not found"."""
        async with self._sessions() as session, session.begin():
            grant = await self._authorizer.require_repo_access(
                session, user, repository_id, Permission.ADMIN
            )
            target = await consents.consent_target(session, grant)
            if target is None:
                raise NotFoundError()
            return target, await self._state(session, grant)

    async def _ask_github(
        self, user: SignedInUser, repository_id: int, target: ConsentTarget
    ) -> AdminCheck:
        """Step 3. Called with no transaction open."""
        if self._verifier is None:
            raise ServiceUnavailableError("Sign in with GitHub is not configured.")
        return await self._verifier.verify(user, repository_id, target)

    @staticmethod
    def _refusal(check: AdminCheck) -> Exception:
        if check.verdict is Verdict.DENIED:
            # The same answer as for a repository that does not exist.
            return NotFoundError()
        return ServiceUnavailableError(
            _NOT_CONFIRMED, retry_after_seconds=check.retry_after_seconds
        )

    async def _state(self, session: AsyncSession, grant: RepoGrant) -> ConsentState:
        consent = await consents.active_consent_for_grant(
            session, grant, current_version=self._texts.current_version
        )
        reviews_enabled = await reviews.reviews_allowed_for_grant(
            session, grant, current_version=self._texts.current_version
        )
        return self._as_state(grant, consent, reviews_enabled)

    def _as_state(
        self, grant: RepoGrant, consent: ActiveConsent | None, reviews_enabled: bool
    ) -> ConsentState:
        return ConsentState(
            repository_id=grant.repository_id,
            active=consent is not None,
            current_text_version=self._texts.current_version,
            granted_at=None if consent is None else consent.granted_at,
            granted_by_you=(
                consent is not None and consent.granted_by_user_id == grant.user_id
            ),
            reviews_enabled=reviews_enabled,
            can_change=allows(grant.permission, Permission.ADMIN),
        )
