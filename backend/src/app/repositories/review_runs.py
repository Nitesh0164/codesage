"""Queries for the ``review_runs`` table.

Writing: the system records why a pull request event was not reviewed
(``record_skipped_run``). One delivery is one run, however often it is
delivered or tried again.

Reading: a user, through the ``RepoGrant`` of the repository. The grant says
which repository; the statement adds which of its runs: only those recorded
under the installation the repository belongs to NOW. A repository that was
transferred keeps its row, so without that condition its new owner would
read the former owner's history (see ``app.models.review_run``).

The manual check (``app.services.synthetic``) looks at what it caused itself,
as the system: ``list_installation_runs``.

Nothing here changes or deletes a run, and nothing commits.
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Installation,
    RepoAccess,
    Repository,
    ReviewRun,
    ReviewRunStatus,
)
from app.repositories.context import RepoGrant, SystemContext, require_grant
from app.repositories.repo_access import effective_rows

MAX_PAGE_SIZE = 100
# One more than a page: the extra row answers "is there a next page?".
MAX_ROWS = MAX_PAGE_SIZE + 1


def _require(ctx: object) -> SystemContext:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
    return ctx


async def record_skipped_run(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    repository_id: int,
    installation_id: int,
    delivery_id: str,
    pull_request_number: int,
    status: ReviewRunStatus,
    event_received_at: datetime,
) -> bool:
    """Record that this event was not reviewed, and why.

    ``repository_id`` and ``installation_id`` are the two values of one
    ``reviews.EventGate``: read together, in the statement that gave the
    answer. True if this call wrote the run; False if the delivery has one
    already, which then stays exactly as it is.

    The insert takes a ``FOR KEY SHARE`` lock on the repository's and the
    installation's row (their foreign keys). That gets along with
    everything a person does to consent or to the switch: a pull request
    event never makes a withdrawal wait and never makes it fail.
    """
    _require(ctx)
    inserted = await session.execute(
        insert(ReviewRun)
        .values(
            repository_id=repository_id,
            installation_id=installation_id,
            delivery_id=delivery_id,
            pull_request_number=pull_request_number,
            status=status.value,
            event_received_at=event_received_at,
        )
        .on_conflict_do_nothing(index_elements=[ReviewRun.delivery_id])
        .returning(ReviewRun.id)
    )
    return inserted.scalar_one_or_none() is not None


async def list_runs(
    session: AsyncSession, ctx: RepoGrant, *, limit: int
) -> list[ReviewRun]:
    """The newest runs of the grant's repository, newest first.

    Takes no repository id: the grant says which one. Any permission will
    do. Built on the one definition of access (``effective_rows``), so if
    the repository moved to another installation since the grant was issued,
    the answer is empty: neither the runs of before nor those of after.
    """
    grant = require_grant(session, ctx)
    if type(limit) is not int or not 1 <= limit <= MAX_ROWS:
        raise ValueError("limit is out of range")
    found = await session.execute(
        effective_rows(grant.user_id, grant.fresh_after)
        .join(ReviewRun, ReviewRun.repository_id == RepoAccess.repository_id)
        .where(
            RepoAccess.repository_id == grant.repository_id,
            # THE tenant filter: recorded under the installation that has
            # the repository today. Never a former owner's runs.
            ReviewRun.installation_id == Repository.installation_id,
        )
        .with_only_columns(ReviewRun)
        .order_by(ReviewRun.id.desc())
        .limit(limit)
    )
    return list(found.scalars())


async def list_installation_runs(
    session: AsyncSession, ctx: SystemContext, installation: Installation
) -> list[ReviewRun]:
    """Every run recorded under an installation, oldest first.

    For the manual check, never for a user: a user is answered by
    ``list_runs``.
    """
    _require(ctx)
    result = await session.execute(
        select(ReviewRun)
        .where(ReviewRun.installation_id == installation.id)
        .order_by(ReviewRun.id)
    )
    return list(result.scalars())
