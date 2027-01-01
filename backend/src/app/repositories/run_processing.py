"""Queries for working through a review run: start, commits, end, and the sweep.

Every step is one conditional UPDATE. Whoever comes second changes no row and is
told so: two workers never start the same run, and a run that somebody ended
meanwhile (a newer push, the sweep) is not ended again. A trigger keeps the
direction (migration 0014).

Whether a run MAY go on is not answered here but by
``review_runs.may_process_run``. Nothing here commits.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import ColumnElement, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Installation,
    PullRequest,
    Repository,
    ReviewRun,
    ReviewRunStatus,
    RunEnd,
)
from app.repositories.context import SystemContext


@dataclass(frozen=True)
class RunTarget:
    """Which pull request a run is about. Our ids and GitHub's."""

    run_id: int
    repository_id: int
    installation_id: int
    github_repository_id: int
    github_installation_id: int
    pull_request_number: int


async def start_run(
    session: AsyncSession,
    ctx: SystemContext,
    run_id: int,
    *,
    accepted_since: datetime,
    now: datetime,
) -> RunTarget | None:
    """Take a queued run. ``None``: it is not queued (any more), or too old."""
    _require(ctx)
    started = (
        await session.execute(
            update(ReviewRun)
            .where(
                ReviewRun.id == run_id,
                ReviewRun.status == ReviewRunStatus.QUEUED,
                ReviewRun.created_at >= accepted_since,
            )
            .values(status=ReviewRunStatus.RUNNING, started_at=now)
            .returning(ReviewRun.id)
            .execution_options(synchronize_session=False)
        )
    ).scalar_one_or_none()
    if started is None:
        return None
    found = await session.execute(
        select(
            ReviewRun.id,
            ReviewRun.repository_id,
            ReviewRun.installation_id,
            Repository.github_repository_id,
            # Of the run, not of the repository: after a transfer the gate says no.
            Installation.github_installation_id,
            ReviewRun.pull_request_number,
        )
        .join(Repository, Repository.id == ReviewRun.repository_id)
        .join(Installation, Installation.id == ReviewRun.installation_id)
        .where(ReviewRun.id == run_id)
    )
    return RunTarget(*found.one())


async def note_commits(
    session: AsyncSession,
    ctx: SystemContext,
    target: RunTarget,
    *,
    head_sha: str,
    base_sha: str,
    now: datetime,
) -> bool:
    """Write down what is reviewed. False: the run is not under way any more.

    Not for a run that has its commits already: the trigger refuses others.
    """
    _require(ctx)
    noted = await session.execute(
        update(ReviewRun)
        .where(
            ReviewRun.id == target.run_id,
            ReviewRun.status == ReviewRunStatus.RUNNING,
        )
        .values(head_sha=head_sha, base_sha=base_sha)
        .returning(ReviewRun.id)
        .execution_options(synchronize_session=False)
    )
    if noted.scalar_one_or_none() is None:
        return False
    commits = {"head_sha": head_sha, "base_sha": base_sha, "updated_at": now}
    await session.execute(
        insert(PullRequest)
        .values(
            repository_id=target.repository_id,
            installation_id=target.installation_id,
            number=target.pull_request_number,
            **commits,
        )
        .on_conflict_do_update(
            index_elements=[
                PullRequest.repository_id,
                PullRequest.installation_id,
                PullRequest.number,
            ],
            set_=commits,
        )
    )
    return True


async def note_coverage(
    session: AsyncSession,
    ctx: SystemContext,
    run_id: int,
    *,
    reviewed: int,
    left_out: int,
) -> bool:
    """``reviewed``: how many of the changed files the model has looked at.
    ``left_out``: how many it has not seen, or not all of. A file can be in both.
    False: the run is not under way."""
    _require(ctx)
    noted = await session.execute(
        update(ReviewRun)
        .where(ReviewRun.id == run_id, ReviewRun.status == ReviewRunStatus.RUNNING)
        .values(files_reviewed=reviewed, files_left_out=left_out)
        .returning(ReviewRun.id)
        .execution_options(synchronize_session=False)
    )
    return noted.scalar_one_or_none() is not None


async def was_reviewed(
    session: AsyncSession,
    ctx: SystemContext,
    target: RunTarget,
    *,
    head_sha: str,
    base_sha: str,
) -> bool:
    """Whether a review of exactly these commits was completed, without a file left
    out. Otherwise the next event may complete it."""
    _require(ctx)
    found = await session.execute(
        select(
            exists().where(
                ReviewRun.repository_id == target.repository_id,
                ReviewRun.installation_id == target.installation_id,
                ReviewRun.pull_request_number == target.pull_request_number,
                ReviewRun.head_sha == head_sha,
                ReviewRun.base_sha == base_sha,
                ReviewRun.status == ReviewRunStatus.COMPLETED,
                # NULL is a run from before the reviews.
                func.coalesce(ReviewRun.files_left_out, 0) == 0,
            )
        )
    )
    return bool(found.scalar_one())


async def end_run(
    session: AsyncSession,
    ctx: SystemContext,
    run_id: int,
    end: RunEnd | None,
    *,
    now: datetime,
) -> bool:
    """``None``: completed. False: somebody else has ended it."""
    _require(ctx)
    ended = await session.execute(
        update(ReviewRun)
        .where(ReviewRun.id == run_id, ReviewRun.status == ReviewRunStatus.RUNNING)
        .values(
            status=ReviewRunStatus.COMPLETED if end is None else end.status,
            end_reason=None if end is None else end.value,
            finished_at=now,
        )
        .returning(ReviewRun.id)
        .execution_options(synchronize_session=False)
    )
    return ended.scalar_one_or_none() is not None


async def queued_runs(
    session: AsyncSession, ctx: SystemContext, *, limit: int
) -> list[int]:
    """The oldest ones first."""
    _require(ctx)
    found = await session.execute(
        select(ReviewRun.id)
        .where(ReviewRun.status == ReviewRunStatus.QUEUED)
        .order_by(ReviewRun.id)
        .limit(limit)
    )
    return list(found.scalars())


async def end_overdue(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    queued_before: datetime,
    started_before: datetime,
    now: datetime,
) -> tuple[int, int]:
    """End what waited too long, and what a crashed worker left behind.

    Rows somebody holds at this moment are left for the next time. Returns how
    many there were of each.
    """
    _require(ctx)
    waiting = await _end_all(
        session,
        ReviewRun.status == ReviewRunStatus.QUEUED,
        ReviewRun.created_at < queued_before,
        end=RunEnd.TOO_OLD,
        now=now,
    )
    left_behind = await _end_all(
        session,
        ReviewRun.status == ReviewRunStatus.RUNNING,
        ReviewRun.started_at < started_before,
        end=RunEnd.TIMED_OUT,
        now=now,
    )
    return waiting, left_behind


async def _end_all(
    session: AsyncSession, *which: ColumnElement[bool], end: RunEnd, now: datetime
) -> int:
    found = (
        select(ReviewRun.id)
        .where(*which)
        .order_by(ReviewRun.id)
        .with_for_update(skip_locked=True)
        # A query of its own, not about the row that is being updated.
        .correlate(None)
    )
    ended = await session.execute(
        update(ReviewRun)
        .where(ReviewRun.id.in_(found))
        .values(status=end.status, end_reason=end.value, finished_at=now)
        .returning(ReviewRun.id)
        .execution_options(synchronize_session=False)
    )
    return len(ended.all())


def _require(ctx: object) -> None:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
