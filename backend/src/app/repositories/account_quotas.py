"""Queries for ``account_quotas``: how many reviews an account may have.

Only stored and read here. Nothing here commits.
"""

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AccountQuota
from app.repositories.context import SystemContext


async def quota_for(
    session: AsyncSession, ctx: SystemContext, github_account_id: int
) -> AccountQuota | None:
    """What was set for this account.

    ``None`` means that nothing was set. It does NOT mean "unlimited": the
    caller has to fall back to a default limit, or refuse.
    """
    _require(ctx)
    _require_account(github_account_id)
    found = await session.execute(
        select(AccountQuota)
        .where(AccountQuota.github_account_id == github_account_id)
        .execution_options(populate_existing=True)
    )
    return found.scalar_one_or_none()


async def set_quota(
    session: AsyncSession,
    ctx: SystemContext,
    github_account_id: int,
    *,
    reviews_per_day: int,
    reviews_per_month: int,
) -> AccountQuota:
    """Create or replace the quota. Zero means: no reviews.

    The database refuses a negative number, and more per day than per month.
    """
    _require(ctx)
    _require_account(github_account_id)
    numbers = {
        "reviews_per_day": reviews_per_day,
        "reviews_per_month": reviews_per_month,
    }
    # One statement, so two callers at once cannot both try to create the row.
    written = await session.execute(
        insert(AccountQuota)
        .values(github_account_id=github_account_id, **numbers)
        .on_conflict_do_update(
            index_elements=[AccountQuota.github_account_id],
            # `onupdate` of the model does not run for an upsert.
            set_={**numbers, "updated_at": func.now()},
        )
        .returning(AccountQuota)
        .execution_options(populate_existing=True)
    )
    return written.scalar_one()


def _require_account(github_account_id: object) -> None:
    # `type(...) is int`: True must not pass as account 1.
    if type(github_account_id) is not int or github_account_id <= 0:
        raise ValueError("not a GitHub account id")


def _require(ctx: object) -> None:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
