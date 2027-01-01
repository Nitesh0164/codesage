"""How many reviews an account gets, and accepting one within that number.

An account is the user or organisation at GitHub. It has so many reviews per
UTC day and per UTC month (``account_quotas``, or the defaults). What counts is
every review that was ACCEPTED, however it ended; a blocked one does not.

``accept_run`` counts and records in one transaction, while it holds the turn
of the account. Two events at once therefore count one after the other, and
the second one sees the first.

What the quota cannot stop: one person with several GitHub accounts has the
quota of each, and a repository that is transferred brings a fresh one with
its new owner. The global budget (``app.services.budget_reserve``) is the limit
for that.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ReviewRunStatus
from app.repositories.account_quotas import quota_for
from app.repositories.context import SystemContext
from app.repositories.review_intake import (
    account_of,
    add_run,
    count_reviews,
    run_of_delivery,
    supersede_older,
    take_account_turn,
)
from app.repositories.reviews import ReceivedEvent


@dataclass(frozen=True)
class QuotaDefaults:
    """For an account nothing was set for. There is no "unlimited"."""

    reviews_per_day: int
    reviews_per_month: int

    def __post_init__(self) -> None:
        for number in (self.reviews_per_day, self.reviews_per_month):
            # `type(...) is int`: True must not pass as one review.
            if type(number) is not int:
                raise ValueError("a quota is a whole number")
        if not 0 <= self.reviews_per_day <= self.reviews_per_month:
            raise ValueError("a quota is not negative, and a day is within its month")


class QuotaExhausted(StrEnum):
    DAY = "day"
    MONTH = "month"
    # The quota is zero. No later day changes that.
    NO_REVIEWS = "no_reviews"


@dataclass(frozen=True)
class Accepted:
    run_id: int
    # ``queued`` or ``quota_blocked``; with ``created`` False, whatever became of
    # the run since.
    status: ReviewRunStatus
    created: bool


async def quota_exhausted(
    session: AsyncSession,
    ctx: SystemContext,
    github_account_id: int,
    *,
    defaults: QuotaDefaults,
    now: datetime,
) -> QuotaExhausted | None:
    """Why the account gets no review at ``now``. ``None``: it gets one.

    Only whoever holds the turn of the account may act on a ``None``.
    """
    quota = await quota_for(session, ctx, github_account_id) or defaults
    if quota.reviews_per_day == 0:
        # A month of zero has a day of zero as well.
        return QuotaExhausted.NO_REVIEWS
    used = await count_reviews(session, ctx, github_account_id, now=now)
    # The month first: if both are used up, tomorrow changes nothing.
    if used.this_month >= quota.reviews_per_month:
        return QuotaExhausted.MONTH
    if used.today >= quota.reviews_per_day:
        return QuotaExhausted.DAY
    return None


async def accept_run(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    repository_id: int,
    installation_id: int,
    delivery_id: str,
    pull_request_number: int,
    event: ReceivedEvent,
    defaults: QuotaDefaults,
    now: datetime,
) -> Accepted:
    """Record an event the gate has ALLOWED, as ``queued`` or ``quota_blocked``.

    Inside the caller's transaction; never commits. ``repository_id`` and
    ``installation_id`` are those of one ``EventGate``, ``event`` is what that
    gate was asked with, and ``now`` is ``database_now`` of this transaction.

    There is no parameter for the account, on purpose: it is looked up from
    the installation, so one account can never use up the reviews of another.

    The caller must not do this for a second account in the same
    transaction: two that do it in different orders would wait for each
    other.
    """
    if event.authorized_consent_id is None or event.authorized_switch_on_number is None:
        raise ValueError("an event that was not authorized is not accepted")
    account = await account_of(session, ctx, installation_id)
    await take_account_turn(session, ctx, account)
    known = await run_of_delivery(session, ctx, delivery_id)
    if known is not None:
        return Accepted(known.run_id, known.status, created=False)
    exhausted = await quota_exhausted(session, ctx, account, defaults=defaults, now=now)
    status = (
        ReviewRunStatus.QUEUED if exhausted is None else ReviewRunStatus.QUOTA_BLOCKED
    )
    run_id = await add_run(
        session,
        ctx,
        repository_id=repository_id,
        installation_id=installation_id,
        delivery_id=delivery_id,
        pull_request_number=pull_request_number,
        status=status,
        event=event,
        now=now,
    )
    if status is ReviewRunStatus.QUEUED:
        # A blocked one replaces nothing: nobody would review in its place.
        await supersede_older(session, ctx, run_id, now=now)
    return Accepted(run_id, status, created=True)
