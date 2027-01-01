"""Review a pull request again, because a person asked for it.

Nothing that may have cost money is ever tried again by itself. This is the way to do it
by hand, for a review that failed or left files out.

    1. the user may WRITE to the repository, and the run is one of it   otherwise 404
    2. it failed or left files out, and nothing newer came              otherwise 409
    3. the gate, with what is authorized at this moment                 otherwise 409
    4. the quota of the account                                         otherwise 409
    5. a new run, and an entry in the audit log, in one transaction

**It is a new run like any other.** It goes through the same intake as an event of
GitHub (``accept_run``), counts toward the quota, and everything is asked again before
every call. Whether the pull request is still open is asked at GitHub when the run
starts, before any code is read: if not, it ends as ``pull_request_closed``.

**Two clicks are one run.** The new run is called after the one it repeats, and a name
exists once. If the new one fails as well, that one can be repeated.

**A refusal leaves nothing behind**, also if the quota is used up: a blocked run would
be the newest one of its pull request, and the old one could not be repeated tomorrow.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import ClassVar

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.permissions import Permission
from app.core.clock import Clock, utc_now
from app.core.errors import ConflictError, ConsentRequiredError, NotFoundError
from app.models import ReviewRun, ReviewRunStatus
from app.repositories.audit_log import RERUN_ACTION, add_repository_entry
from app.repositories.budget_reserve import database_now
from app.repositories.context import RepoGrant, SystemContext
from app.repositories.rerun import event_of_now, hold_place, is_newest
from app.repositories.review_intake import (
    account_of,
    run_of_delivery,
    take_account_turn,
)
from app.repositories.review_runs import get_run
from app.repositories.reviews import ReviewGate, review_gate_for_event
from app.services.consents import RequestRecord
from app.services.repo_authz import RepoAuthorizer
from app.services.review_quota import QuotaDefaults, accept_run
from app.services.sessions import SignedInUser

log = structlog.get_logger(__name__)

RERUN = SystemContext("review_rerun")

Enqueue = Callable[[int], Awaitable[bool]]


class NotRepeatableError(ConflictError):
    code: ClassVar[str] = "run_not_repeatable"
    default_message: ClassVar[str] = (
        "Only the newest review of a pull request can be repeated, and only if it "
        "failed or left files out."
    )


class ReviewsOffError(ConflictError):
    code: ClassVar[str] = "reviews_off"
    default_message: ClassVar[str] = "The reviews of this repository are switched off."


class QuotaUsedUpError(ConflictError):
    code: ClassVar[str] = "quota_used_up"
    default_message: ClassVar[str] = "The account has no review left. Try again later."


@dataclass(frozen=True)
class Repeated:
    run_id: int
    # False: somebody has asked for it already, and this is that run.
    created: bool


class RerunService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        max_age: timedelta,
        text_version: str,
        quota: QuotaDefaults,
        enqueue: Enqueue,
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        self._authorizer = RepoAuthorizer(max_age=max_age, clock=clock)
        # The only version for which a consent counts.
        self._text_version = text_version
        self._quota = quota
        self._enqueue = enqueue
        self._clock = clock

    async def rerun(
        self,
        user: SignedInUser,
        repository_id: int,
        run_id: int,
        *,
        request: RequestRecord,
    ) -> Repeated:
        async with self._sessions() as session, session.begin():
            grant = await self._authorizer.require_repo_access(
                session, user, repository_id, Permission.WRITE
            )
            repeated = await self._accept(session, grant, run_id, request)
        log.info(
            "review_repeated",
            user_id=user.user_id,
            repository_id=repository_id,
            review_run_id=run_id,
            new_run_id=repeated.run_id,
            created=repeated.created,
        )
        # Only after the COMMIT: an earlier job would find nothing.
        if repeated.created:
            await self._queue(repeated.run_id)
        return repeated

    async def _accept(
        self,
        session: AsyncSession,
        grant: RepoGrant,
        run_id: int,
        request: RequestRecord,
    ) -> Repeated:
        run = await get_run(session, grant, run_id)
        if run is None:
            raise NotFoundError()
        if not _may_be_repeated(run):
            raise NotRepeatableError()
        place = await hold_place(session, grant, run_id)
        if place is None:
            raise ConflictError("The repository is being changed. Try again.")
        # From here on no other event of this account is accepted.
        account = await account_of(session, RERUN, place.installation_id)
        await take_account_turn(session, RERUN, account)
        # No delivery can have this name: a colon is not allowed in their ids
        # (``app.github.webhook_events``).
        name = f"rerun:{run_id}"
        known = await run_of_delivery(session, RERUN, name)
        if known is not None:
            return Repeated(known.run_id, created=False)
        if not await is_newest(session, RERUN, run_id):
            raise NotRepeatableError()

        now = self._clock()
        event = await event_of_now(
            session, RERUN, place, current_version=self._text_version, now=now
        )
        found = await review_gate_for_event(
            session,
            RERUN,
            github_installation_id=place.github_installation_id,
            github_repository_id=place.github_repository_id,
            event=event,
            current_version=self._text_version,
        )
        if found is None or found.gate is ReviewGate.NO_CONSENT:
            raise ConsentRequiredError()
        if found.gate is not ReviewGate.ALLOWED:
            raise ReviewsOffError()
        accepted = await accept_run(
            session,
            RERUN,
            repository_id=found.repository_id,
            installation_id=found.installation_id,
            delivery_id=name,
            pull_request_number=run.pull_request_number,
            event=event,
            defaults=self._quota,
            now=await database_now(session, RERUN),
        )
        if accepted.status is not ReviewRunStatus.QUEUED:
            # Takes the blocked run back, see above.
            raise QuotaUsedUpError()
        await add_repository_entry(
            session,
            grant,
            action=RERUN_ACTION,
            method=request.method,
            route=request.route,
            request_id=request.request_id,
            now=now,
        )
        return Repeated(accepted.run_id, created=True)

    async def _queue(self, run_id: int) -> None:
        """If this fails the sweep of the review worker finds the run in a minute."""
        try:
            await self._enqueue(run_id)
            return
        except Exception as exc:
            problem = type(exc).__name__
        log.warning("rerun_not_queued", review_run_id=run_id, error_type=problem)


def _may_be_repeated(run: ReviewRun) -> bool:
    """An end is final (trigger), so nobody has to ask twice."""
    if run.status == ReviewRunStatus.FAILED:
        return True
    return run.status == ReviewRunStatus.COMPLETED and bool(run.files_left_out)
