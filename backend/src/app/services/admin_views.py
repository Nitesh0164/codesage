"""What the administrator pages show, put together for reading.

Money is ``Decimal`` all the way; the routes turn it into text, never into a float. A
day or month without any call has no row yet. It is shown with the limit it would
start with.

``openai_live`` comes from the environment and is only shown. Nothing here can change
it, and no route can.
"""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.errors import NotFoundError, ServiceUnavailableError
from app.core.money import limit_usd
from app.models import BudgetPeriodKind
from app.repositories import admin_reads
from app.repositories.admin_reads import (
    AccountRow,
    ApprovedRepository,
    OpenReservation,
    Spending,
    SwitchState,
    UserRow,
)
from app.repositories.context import AdminContext
from app.services.model_prices import PriceUnavailableError, usable_price
from app.services.paging import rows_to_fetch, split_page

__all__ = ["AccountView", "AdminViews", "Spending"]

NOTHING = Decimal(0)


@dataclass(frozen=True)
class DefaultLimits:
    """What a new day or month starts with. From the settings, rounded down."""

    global_day: Decimal
    global_month: Decimal
    account_month: Decimal

    @classmethod
    def of(cls, settings: Settings) -> "DefaultLimits":
        return cls(
            global_day=limit_usd(settings.budget_global_daily_usd),
            global_month=limit_usd(settings.budget_global_monthly_usd),
            account_month=limit_usd(settings.budget_account_monthly_usd),
        )


@dataclass(frozen=True)
class BudgetView:
    day: Spending
    month: Spending
    defaults: DefaultLimits


@dataclass(frozen=True)
class PriceView:
    """Dollars per million tokens."""

    id: int
    effective_from: datetime
    input_usd: Decimal
    cached_input_usd: Decimal
    cache_write_usd: Decimal
    output_usd: Decimal
    # Whether it is for calls as long as the settings allow.
    covers_longest_call: bool


@dataclass(frozen=True)
class SettingsView:
    switches: SwitchState
    openai_live: bool
    model: str
    effort_review: str
    effort_tests: str
    # None: no price, so no call is possible.
    price: PriceView | None


@dataclass(frozen=True)
class AccountView:
    github_account_id: int
    account_login: str
    reviews_per_day: int
    reviews_per_month: int
    quota_is_default: bool
    reviews_today: int
    reviews_this_month: int
    budget: Spending


@dataclass(frozen=True)
class AccountPage:
    accounts: list[AccountView]
    next_after: int | None


@dataclass(frozen=True)
class ReservationPage:
    reservations: list[OpenReservation]
    next_after: int | None


@dataclass(frozen=True)
class ApprovalPage:
    repositories: list[ApprovedRepository]
    next_after: int | None


@dataclass(frozen=True)
class UserPage:
    users: list[UserRow]
    next_after: int | None


class AdminViews:
    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], settings: Settings
    ) -> None:
        self._sessions = session_factory
        self._settings = settings
        self._defaults = DefaultLimits.of(settings)

    async def budget(self, admin: AdminContext) -> BudgetView:
        async with self._sessions() as session, session.begin():
            now = await admin_reads.database_now(session, admin)
            day, month = [
                await admin_reads.global_spending(session, admin, kind, now=now)
                for kind in (BudgetPeriodKind.DAY, BudgetPeriodKind.MONTH)
            ]
        today = now.date()
        return BudgetView(
            day=day or _untouched(today, self._defaults.global_day),
            month=month
            or _untouched(today.replace(day=1), self._defaults.global_month),
            defaults=self._defaults,
        )

    async def settings(self, admin: AdminContext) -> SettingsView:
        async with self._sessions() as session, session.begin():
            now = await admin_reads.database_now(session, admin)
            switches = await admin_reads.switch_state(session, admin)
            try:
                found = await usable_price(session, self._settings.llm_model, now=now)
            except PriceUnavailableError:
                found = None
        if switches is None:
            # Everything counts as off then. Showing that as a choice somebody made
            # would be wrong.
            raise ServiceUnavailableError("The switches are missing.")
        longest = self._settings.llm_max_input_tokens_per_call
        return SettingsView(
            switches=switches,
            openai_live=self._settings.openai_live,
            model=self._settings.llm_model,
            effort_review=self._settings.llm_reasoning_effort_review,
            effort_tests=self._settings.llm_reasoning_effort_tests,
            price=None
            if found is None
            else PriceView(
                id=found.id,
                effective_from=found.effective_from,
                input_usd=found.input_usd_per_mtok,
                cached_input_usd=found.cached_input_usd_per_mtok,
                cache_write_usd=found.cache_write_usd_per_mtok,
                output_usd=found.output_usd_per_mtok,
                covers_longest_call=found.max_input_tokens >= longest,
            ),
        )

    async def accounts(
        self, admin: AdminContext, *, limit: int, after_id: int | None = None
    ) -> AccountPage:
        async with self._sessions() as session, session.begin():
            now = await admin_reads.database_now(session, admin)
            found = await admin_reads.accounts(
                session, admin, now=now, limit=rows_to_fetch(limit), after_id=after_id
            )
        page, more = split_page(found, limit)
        return AccountPage(
            accounts=[self._account(row, now.date()) for row in page],
            next_after=page[-1].github_account_id if more else None,
        )

    async def account(self, admin: AdminContext, github_account_id: int) -> AccountView:
        async with self._sessions() as session, session.begin():
            now = await admin_reads.database_now(session, admin)
            found = await admin_reads.accounts(
                session, admin, now=now, limit=1, only=github_account_id
            )
        if not found:
            raise NotFoundError()
        return self._account(found[0], now.date())

    def _account(self, row: AccountRow, today: date) -> AccountView:
        per_day, per_month = row.reviews_per_day, row.reviews_per_month
        is_default = per_day is None or per_month is None
        if per_day is None or per_month is None:
            per_day = self._settings.quota_reviews_per_day
            per_month = self._settings.quota_reviews_per_month
        return AccountView(
            github_account_id=row.github_account_id,
            account_login=row.account_login,
            reviews_per_day=per_day,
            reviews_per_month=per_month,
            quota_is_default=is_default,
            reviews_today=row.reviews_today,
            reviews_this_month=row.reviews_this_month,
            budget=row.spending
            or _untouched(today.replace(day=1), self._defaults.account_month),
        )

    async def reservations(
        self, admin: AdminContext, *, limit: int, after_id: int | None = None
    ) -> ReservationPage:
        async with self._sessions() as session, session.begin():
            found = await admin_reads.open_reservations(
                session, admin, limit=rows_to_fetch(limit), after_id=after_id
            )
        page, more = split_page(found, limit)
        return ReservationPage(page, page[-1].id if more else None)

    async def approvals(
        self, admin: AdminContext, *, limit: int, after_id: int | None = None
    ) -> ApprovalPage:
        async with self._sessions() as session, session.begin():
            found = await admin_reads.sandbox_approvals(
                session, admin, limit=rows_to_fetch(limit), after_id=after_id
            )
        page, more = split_page(found, limit)
        return ApprovalPage(page, page[-1].repository_id if more else None)

    async def users(
        self, admin: AdminContext, *, limit: int, after_id: int | None = None
    ) -> UserPage:
        async with self._sessions() as session, session.begin():
            found = await admin_reads.users(
                session, admin, limit=rows_to_fetch(limit), after_id=after_id
            )
        page, more = split_page(found, limit)
        return UserPage(page, page[-1].id if more else None)


def _untouched(starts_on: date, limit: Decimal) -> Spending:
    return Spending(starts_on, limit, NOTHING, NOTHING)
