"""What the GitHub account of a signed-in user has used.

There is no parameter for the account: it is looked up from the user who asks, so
nobody can be shown the numbers of another one. An organisation is an account of its
own and nobody signs in as one, so its numbers are not told here to anybody.

Only reads. In particular no budget row is created: that is for a call that spends.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AccountQuota,
    BudgetPeriod,
    BudgetPeriodKind,
    BudgetScope,
    User,
)
from app.repositories.context import UserContext, require_user
from app.repositories.review_intake import (
    ReviewCount,
    accepted_reviews,
    start_of_day,
)


@dataclass(frozen=True)
class OwnUsage:
    reviews: ReviewCount
    # None: nothing was set for this account, so the defaults count.
    quota: AccountQuota | None
    # This month. None: no call was paid for yet.
    budget: BudgetPeriod | None


async def own_usage(
    session: AsyncSession, ctx: UserContext, *, now: datetime
) -> OwnUsage:
    """In the UTC day and the UTC month of ``now``."""
    user = require_user(ctx)
    found = await session.execute(
        select(User.github_user_id).where(User.id == user.user_id)
    )
    # GitHub counts users and organisations together: a user's id is also the id of
    # the account that owns their repositories.
    account = found.scalar_one()
    today, this_month = (await session.execute(accepted_reviews(account, now))).one()
    quota = await session.execute(
        select(AccountQuota).where(AccountQuota.github_account_id == account)
    )
    budget = await session.execute(
        select(BudgetPeriod).where(
            BudgetPeriod.scope == BudgetScope.ACCOUNT,
            BudgetPeriod.period == BudgetPeriodKind.MONTH,
            BudgetPeriod.starts_on == start_of_day(now).date().replace(day=1),
            BudgetPeriod.github_account_id == account,
        )
    )
    return OwnUsage(
        reviews=ReviewCount(today=today, this_month=this_month),
        quota=quota.scalar_one_or_none(),
        budget=budget.scalar_one_or_none(),
    )
