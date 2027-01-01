"""What a signed-in user is shown about their own use: reviews and money.

Both belong to the user's own GitHub account and count what was done for the
repositories of that account, whoever opened the pull request. The numbers of an
organisation are not shown: they would tell a reader of one repository something about
all the others.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock, utc_now
from app.core.money import limit_usd
from app.repositories.context import UserContext
from app.repositories.own_usage import own_usage
from app.repositories.review_intake import start_of_day, start_of_next_month
from app.services.review_quota import QuotaDefaults
from app.services.sessions import SignedInUser


@dataclass(frozen=True)
class OwnUsageView:
    reviews_today: int
    reviews_per_day: int
    reviews_this_month: int
    reviews_per_month: int
    spent_usd: Decimal
    # What calls under way can still cost at most.
    reserved_usd: Decimal
    limit_usd: Decimal
    # When the counting begins again.
    day_ends_at: datetime
    month_ends_at: datetime


class UsageViewService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        quota: QuotaDefaults,
        account_month_usd: Decimal,
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        self._quota = quota
        # Rounded as the budget does it, for a month that has no row yet.
        self._account_month_usd = limit_usd(account_month_usd)
        self._clock = clock

    async def own(self, user: SignedInUser) -> OwnUsageView:
        now = self._clock()
        async with self._sessions() as session, session.begin():
            used = await own_usage(session, UserContext(user.user_id), now=now)
        quota, budget = used.quota or self._quota, used.budget
        return OwnUsageView(
            reviews_today=used.reviews.today,
            reviews_per_day=quota.reviews_per_day,
            reviews_this_month=used.reviews.this_month,
            reviews_per_month=quota.reviews_per_month,
            spent_usd=budget.spent_usd if budget else Decimal(0),
            reserved_usd=budget.reserved_usd if budget else Decimal(0),
            limit_usd=budget.limit_usd if budget else self._account_month_usd,
            day_ends_at=start_of_day(now) + timedelta(days=1),
            month_ends_at=start_of_next_month(now),
        )
