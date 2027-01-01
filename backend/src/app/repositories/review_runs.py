"""Queries for the ``review_runs`` table.

Writing: the system records why a pull request event was not reviewed
(``record_skipped_run``). One delivery is one run, however often it is
delivered or tried again.

Reading: a user, through the ``RepoGrant`` of the repository. The grant says
which repository; the statement adds which of its runs: only those recorded
under the installation the repository belongs to NOW. A repository that was
transferred keeps its row, so without that condition its new owner would
read the former owner's history (see ``app.models.review_run``). That is
``runs_of_grant``, and what belongs to a run (findings, tool calls, its
calls to a model) is read through the same statement.

The manual check (``app.services.synthetic``) looks at what it caused itself,
as the system: ``list_installation_runs``.

The budget asks whether a run may be charged to a repository, and gets a yes
or a no: ``is_run_of``. Whoever is about to call GitHub or OpenAI for a run asks
``may_process_run``, every time. After the review, whoever wants to run its tests or
have one of them repaired asks ``may_run_tests``.

Nothing here changes or deletes a run, and nothing commits.
"""

from datetime import datetime

from sqlalchemy import ColumnElement, Select, exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models import (
    AppSettings,
    GeneratedTestStatus,
    Installation,
    RepoAccess,
    Repository,
    ReviewRun,
    ReviewRunStatus,
    StoredTest,
)
from app.models.app_settings import THE_ROW
from app.repositories.context import RepoGrant, SystemContext, require_grant
from app.repositories.repo_access import effective_rows
from app.repositories.reviews import ReceivedEvent, reviews_allowed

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


def runs_of_grant(grant: RepoGrant) -> Select[tuple[int]]:
    """THE tenant filter for everything a user is shown of a run.

    Only the statement. Whoever runs it has checked the grant with
    ``require_grant``, chooses the columns and may join what belongs to a run.
    """
    return (
        effective_rows(grant.user_id, grant.fresh_after)
        .join(ReviewRun, ReviewRun.repository_id == RepoAccess.repository_id)
        .where(
            RepoAccess.repository_id == grant.repository_id,
            # Recorded under the installation that has the repository today.
            # Never a former owner's runs.
            ReviewRun.installation_id == Repository.installation_id,
        )
    )


async def get_run(
    session: AsyncSession, ctx: RepoGrant, run_id: int
) -> ReviewRun | None:
    """One run of the grant's repository. ``None``: it has no such run."""
    grant = require_grant(session, ctx)
    found = await session.execute(
        runs_of_grant(grant).where(ReviewRun.id == run_id).with_only_columns(ReviewRun)
    )
    return found.scalar_one_or_none()


async def list_runs(
    session: AsyncSession, ctx: RepoGrant, *, limit: int, before_id: int | None = None
) -> list[ReviewRun]:
    """The newest runs of the grant's repository, newest first. With
    ``before_id`` only those that are older than that one.

    Takes no repository id: the grant says which one. Any permission will
    do. Built on the one definition of access (``effective_rows``), so if
    the repository moved to another installation since the grant was issued,
    the answer is empty: neither the runs of before nor those of after.
    """
    grant = require_grant(session, ctx)
    if type(limit) is not int or not 1 <= limit <= MAX_ROWS:
        raise ValueError("limit is out of range")
    statement = runs_of_grant(grant).with_only_columns(ReviewRun)
    if before_id is not None:
        statement = statement.where(ReviewRun.id < before_id)
    found = await session.execute(statement.order_by(ReviewRun.id.desc()).limit(limit))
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


async def is_run_of(
    session: AsyncSession, ctx: SystemContext, run_id: int, repository_id: int
) -> bool:
    """Whether this is a run of the repository under its PRESENT installation.

    After a transfer the runs of the former owner do not count: the new one
    does not pay for them. An unknown run is a run of nobody.
    """
    _require(ctx)
    found = await session.execute(
        select(ReviewRun.id)
        .join(Repository, Repository.id == ReviewRun.repository_id)
        .where(
            ReviewRun.id == run_id,
            ReviewRun.repository_id == repository_id,
            ReviewRun.installation_id == Repository.installation_id,
        )
    )
    return found.scalar_one_or_none() is not None


async def may_process_run(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    run_id: int,
    repository_id: int,
    current_version: str,
) -> bool:
    """THE question before every call to GitHub or OpenAI for a run.

    Yes only if the run is still wanted (queued or running) and the gate allows
    its event, with the snapshot the run was created with: the same consent and
    the same switching on, without a gap, under the same installation. See
    ``review_gate_for_event``; as there, the answer is for this moment only.
    """
    _require(ctx)
    return await _still_authorized(
        session,
        run_id,
        repository_id,
        current_version,
        ReviewRun.status.in_([ReviewRunStatus.QUEUED, ReviewRunStatus.RUNNING]),
    )


async def may_run_tests(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    run_id: int,
    repository_id: int,
    current_version: str,
) -> bool:
    """THE question before every container of the sandbox, and before every call to
    GitHub or OpenAI for the tests of a run whose review is over.

    All that ``may_process_run`` asks of the event, and:

    - the review is completed, and no event of the same pull request came after it,
      whatever became of that one,
    - the repository is private and an administrator has approved it,
    - the sandbox is switched on. A missing row of switches is a no,
    - a test was generated for it. So nothing can be asked or started in the name of a
      run that has none.

    "Private" is our copy, and it can be old. So whoever runs code of the repository
    asks GitHub as well (``app.services.sandbox_runs``).

    A pull request from a fork is not refused: of a private repository only somebody who
    was given access can have a fork, or open a pull request.
    """
    _require(ctx)
    newer = aliased(ReviewRun)
    return await _still_authorized(
        session,
        run_id,
        repository_id,
        current_version,
        ReviewRun.status == ReviewRunStatus.COMPLETED,
        ~exists().where(
            newer.repository_id == ReviewRun.repository_id,
            newer.pull_request_number == ReviewRun.pull_request_number,
            newer.id > ReviewRun.id,
        ),
        Repository.private.is_(True),
        Repository.sandbox_approved.is_(True),
        exists().where(
            AppSettings.id == THE_ROW, AppSettings.sandbox_enabled.is_(True)
        ),
        exists().where(
            StoredTest.review_run_id == ReviewRun.id,
            StoredTest.status == GeneratedTestStatus.GENERATED,
        ),
    )


async def _still_authorized(
    session: AsyncSession,
    run_id: int,
    repository_id: int,
    current_version: str,
    *conditions: ColumnElement[bool],
) -> bool:
    """What both questions have in common, once: the consent and the switching on of
    the event still hold, under the same installation. ``conditions``: on the run and
    its repository."""
    run = (
        await session.execute(
            select(
                ReviewRun.event_received_at,
                ReviewRun.authorized_consent_id,
                ReviewRun.authorized_switch_on_number,
            ).where(ReviewRun.id == run_id, ReviewRun.repository_id == repository_id)
        )
    ).one_or_none()
    if run is None:
        return False
    # None of these three ever changes (trigger). All the rest is one statement, so
    # the answer is about one moment.
    event = ReceivedEvent(
        received_at=run.event_received_at,
        authorized_consent_id=run.authorized_consent_id,
        authorized_switch_on_number=run.authorized_switch_on_number,
    )
    found = await session.execute(
        select(reviews_allowed(current_version, event=event))
        .select_from(ReviewRun)
        .join(Repository, Repository.id == ReviewRun.repository_id)
        .where(
            ReviewRun.id == run_id,
            ReviewRun.repository_id == repository_id,
            Repository.installation_id == ReviewRun.installation_id,
            *conditions,
        )
    )
    return found.scalar_one_or_none() is True
