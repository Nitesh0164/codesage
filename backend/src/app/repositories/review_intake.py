"""Queries for accepting a review, and for the one comment that says "no".

Writing: ``add_run`` records an event that passed the consent gate, as accepted
or as blocked by the quota. ``supersede_older`` ends what it replaces.
``claim_notice`` marks a blocked run before the comment about it is posted.
Nothing else of a run is changed here.

Counting: by GitHub's ACCOUNT, over every installation it ever had. An
uninstalled installation keeps its row and its runs, so installing the App
again starts nothing at zero.

Lock order. The webhook worker holds the row of its delivery, then the turn of
the account (``take_account_turn``), then, through the foreign keys of the
INSERT, the rows of the repository and the installation (``FOR KEY SHARE``).
An installation event holds those two rows and never asks for an account's
turn; neither does anybody who gives or withdraws consent. So nobody can
wait in a circle. The comment job takes only the turn of its pull request.

Whether a run may be reviewed is not decided here (``app.repositories.reviews``),
nor what the limits are (``app.services.review_quota``). Nothing here commits.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import Select, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models import (
    Installation,
    Repository,
    ReviewRun,
    ReviewRunStatus,
    RunEnd,
)
from app.models.review_run import COUNTED
from app.repositories.context import SystemContext
from app.repositories.reviews import ReceivedEvent, reviews_allowed


@dataclass(frozen=True)
class RecordedRun:
    run_id: int
    status: ReviewRunStatus


@dataclass(frozen=True)
class ReviewCount:
    """Accepted reviews of one account, however they ended."""

    today: int
    this_month: int


@dataclass(frozen=True)
class NoticeTarget:
    """Where the comment about a blocked run goes. Our ids and GitHub's."""

    run_id: int
    repository_id: int
    github_repository_id: int
    github_installation_id: int
    github_account_id: int
    pull_request_number: int


async def account_of(
    session: AsyncSession, ctx: SystemContext, installation_id: int
) -> int:
    """GitHub's id of the account this installation (our id) belongs to."""
    _require(ctx)
    found = await session.execute(
        select(Installation.account_id).where(Installation.id == installation_id)
    )
    # An unknown one is a mistake of the caller: it raises.
    return found.scalar_one()


async def take_account_turn(
    session: AsyncSession, ctx: SystemContext, github_account_id: int
) -> None:
    """Wait until nobody else is accepting a review for this account; hold
    the turn until the transaction ends.

    There is no row that could be locked instead: an account without a quota
    of its own has none, and may have several installations. Whoever counts
    has to do it in a LATER statement than this one: only that sees what the
    one before has committed.
    """
    _require(ctx)
    await _take_turn(session, f"codesage.review_quota:{github_account_id}")


async def run_of_delivery(
    session: AsyncSession, ctx: SystemContext, delivery_id: str
) -> RecordedRun | None:
    _require(ctx)
    found = await session.execute(
        select(ReviewRun.id, ReviewRun.status).where(
            ReviewRun.delivery_id == delivery_id
        )
    )
    row = found.one_or_none()
    return None if row is None else RecordedRun(row.id, ReviewRunStatus(row.status))


async def count_reviews(
    session: AsyncSession, ctx: SystemContext, github_account_id: int, *, now: datetime
) -> ReviewCount:
    """What counts in the UTC day and the UTC month of ``now``."""
    _require(ctx)
    today, this_month = (
        await session.execute(accepted_reviews(github_account_id, now))
    ).one()
    return ReviewCount(today=today, this_month=this_month)


async def add_run(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    repository_id: int,
    installation_id: int,
    delivery_id: str,
    pull_request_number: int,
    status: ReviewRunStatus,
    event: ReceivedEvent,
    now: datetime,
) -> int:
    """Record the run with the snapshot of its event.

    ``created_at`` is the ``now`` the reviews were counted with: a run counts
    in exactly the day it was measured against. The database refuses a run
    without a snapshot, and a second one for the same delivery.
    """
    _require(ctx)
    run = ReviewRun(
        repository_id=repository_id,
        installation_id=installation_id,
        delivery_id=delivery_id,
        pull_request_number=pull_request_number,
        status=status.value,
        event_received_at=event.received_at,
        created_at=now,
        authorized_consent_id=event.authorized_consent_id,
        authorized_switch_on_number=event.authorized_switch_on_number,
    )
    session.add(run)
    await session.flush()
    return run.id


async def supersede_older(
    session: AsyncSession, ctx: SystemContext, run_id: int, *, now: datetime
) -> int:
    """End the other open runs of the same pull request: this one takes over.

    Every review reads the newest commits, so one is enough. A run under way
    notices before its next call (``may_process_run``). Needs the turn of the
    account, so no two runs can end each other. Returns how many were ended.
    """
    _require(ctx)
    this = aliased(ReviewRun)
    ended = await session.execute(
        update(ReviewRun)
        .where(
            this.id == run_id,
            ReviewRun.id != this.id,
            ReviewRun.repository_id == this.repository_id,
            ReviewRun.installation_id == this.installation_id,
            ReviewRun.pull_request_number == this.pull_request_number,
            ReviewRun.status.in_([ReviewRunStatus.QUEUED, ReviewRunStatus.RUNNING]),
        )
        .values(status=ReviewRunStatus.SUPERSEDED, finished_at=now)
        .returning(ReviewRun.id)
        .execution_options(synchronize_session=False)
    )
    return len(ended.all())


async def notice_target(
    session: AsyncSession, ctx: SystemContext, run_id: int, *, current_version: str
) -> NoticeTarget | None:
    """THE question before a comment about a blocked run, every time.

    The same conditions as ``review_runs.may_process_run``, for a run that is
    ``quota_blocked``: the consent and the switching on of its event still
    hold, under the same installation. ``None``: say nothing.
    """
    _require(ctx)
    found = await session.execute(
        select(
            ReviewRun.repository_id,
            ReviewRun.installation_id,
            ReviewRun.pull_request_number,
            ReviewRun.event_received_at,
            ReviewRun.authorized_consent_id,
            ReviewRun.authorized_switch_on_number,
        ).where(
            ReviewRun.id == run_id,
            ReviewRun.status == ReviewRunStatus.QUOTA_BLOCKED,
        )
    )
    run = found.one_or_none()
    if run is None:
        return None
    event = ReceivedEvent(
        received_at=run.event_received_at,
        authorized_consent_id=run.authorized_consent_id,
        authorized_switch_on_number=run.authorized_switch_on_number,
    )
    place = (
        await session.execute(
            select(
                Repository.github_repository_id,
                Installation.github_installation_id,
                Installation.account_id,
            )
            .join(Installation, Installation.id == Repository.installation_id)
            .where(
                Repository.id == run.repository_id,
                Repository.installation_id == run.installation_id,
                reviews_allowed(current_version, event=event),
            )
        )
    ).one_or_none()
    if place is None:
        return None
    return NoticeTarget(
        run_id=run_id,
        repository_id=run.repository_id,
        github_repository_id=place.github_repository_id,
        github_installation_id=place.github_installation_id,
        github_account_id=place.account_id,
        pull_request_number=run.pull_request_number,
    )


async def take_notice_turn(
    session: AsyncSession, ctx: SystemContext, target: NoticeTarget
) -> None:
    """One at a time per pull request: two blocked runs of it are two rows,
    so a lock on the row would not keep two workers apart."""
    _require(ctx)
    await _take_turn(
        session,
        f"codesage.quota_notice:{target.repository_id}:{target.pull_request_number}",
    )


async def claim_notice(
    session: AsyncSession, ctx: SystemContext, target: NoticeTarget, *, now: datetime
) -> bool:
    """Claim the comment of this pull request and UTC day. False: it is taken.

    Needs the turn (``take_notice_turn``). Asked by repository, not by
    installation: after a transfer it is still the same conversation.
    """
    _require(ctx)
    day = start_of_day(now)
    other = aliased(ReviewRun)
    claimed = await session.execute(
        update(ReviewRun)
        .where(
            ReviewRun.id == target.run_id,
            # Never twice for one run, also not on another day.
            ReviewRun.notice_claimed_at.is_(None),
            ~exists().where(
                other.repository_id == target.repository_id,
                other.pull_request_number == target.pull_request_number,
                other.notice_claimed_at >= day,
                other.notice_claimed_at < day + timedelta(days=1),
            ),
        )
        .values(notice_claimed_at=now)
        .returning(ReviewRun.id)
        .execution_options(synchronize_session=False)
    )
    return claimed.scalar_one_or_none() is not None


def accepted_reviews(github_account_id: int, now: datetime) -> Select[int, int]:
    """THE rule for what counts, as a question: today, and this month. What a user is
    shown (``own_usage``) is then what the quota really does."""
    day = start_of_day(now)
    return (
        select(
            func.count().filter(
                ReviewRun.created_at >= day,
                ReviewRun.created_at < day + timedelta(days=1),
            ),
            func.count(),
        )
        .select_from(ReviewRun)
        .join(Installation, Installation.id == ReviewRun.installation_id)
        .where(
            Installation.account_id == github_account_id,
            ReviewRun.status.in_(sorted(COUNTED)),
            # It was never started: others were in the way.
            ReviewRun.end_reason.is_distinct_from(RunEnd.TOO_OLD),
            ReviewRun.created_at >= day.replace(day=1),
            ReviewRun.created_at < start_of_next_month(now),
        )
    )


def start_of_day(now: datetime) -> datetime:
    # Without an offset nobody knows which day it is.
    if now.utcoffset() is None:
        raise ValueError("a time with an offset is required")
    return now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def start_of_next_month(now: datetime) -> datetime:
    # 32 days after the first is always in the next month.
    return (start_of_day(now).replace(day=1) + timedelta(days=32)).replace(day=1)


async def _take_turn(session: AsyncSession, name: str) -> None:
    # The name keeps the kinds of turns apart, as in ``consents._take_turns``.
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(name, 0)))
    )


def _require(ctx: object) -> None:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
