"""Queries for reviewing a pull request again because somebody asked for it.

Nobody here may WAIT for a lock: the request holds the access row of its user (the
grant), and an installation event may hold the repository and want that row. So the
repository and its installation are taken if they are free (``hold_place``). After that
the INSERT of the new run finds its foreign keys locked already, by itself.

Accepting the run is not done here (``app.services.review_quota.accept_run``).
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models import Installation, Repository, ReviewRun
from app.repositories.context import RepoGrant, SystemContext, require_grant
from app.repositories.review_runs import runs_of_grant
from app.repositories.reviews import ReceivedEvent, authorization_at_receipt


@dataclass(frozen=True)
class Place:
    """Where the run belongs. Our id of the installation, the others are GitHub's."""

    installation_id: int
    github_repository_id: int
    github_installation_id: int


async def hold_place(
    session: AsyncSession, ctx: RepoGrant, run_id: int
) -> Place | None:
    """Where this run of the grant's repository belongs; until the transaction ends
    nobody changes that. ``None``: somebody is changing it right now."""
    grant = require_grant(session, ctx)
    found = await session.execute(
        runs_of_grant(grant)
        .where(ReviewRun.id == run_id)
        .with_only_columns(
            ReviewRun.installation_id,
            Repository.github_repository_id,
            Installation.github_installation_id,
        )
        # FOR KEY SHARE: what a foreign key takes.
        .with_for_update(
            read=True, key_share=True, skip_locked=True, of=[Repository, Installation]
        )
    )
    row = found.one_or_none()
    return None if row is None else Place(*row)


async def is_newest(session: AsyncSession, ctx: SystemContext, run_id: int) -> bool:
    """Whether no event of the same pull request came after it, whatever became of
    that one. Stays true only for whoever holds the turn of the account."""
    _require(ctx)
    newer = aliased(ReviewRun)
    found = await session.execute(
        select(
            ~exists().where(
                newer.repository_id == ReviewRun.repository_id,
                newer.installation_id == ReviewRun.installation_id,
                newer.pull_request_number == ReviewRun.pull_request_number,
                newer.id > ReviewRun.id,
            )
        ).where(ReviewRun.id == run_id)
    )
    return found.scalar_one_or_none() is True


async def event_of_now(
    session: AsyncSession,
    ctx: SystemContext,
    place: Place,
    *,
    current_version: str,
    now: datetime,
) -> ReceivedEvent:
    """The snapshot a webhook delivery would get if it arrived now."""
    _require(ctx)
    consent, switch_on = authorization_at_receipt(
        current_version,
        github_installation_id=place.github_installation_id,
        github_repository_id=place.github_repository_id,
    )
    found = await session.execute(select(consent, switch_on))
    return ReceivedEvent(now, *found.one())


def _require(ctx: object) -> None:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
