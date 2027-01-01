"""What the administrator pages show: money, accounts, switches, approvals, users.

Like ``admin``: every function needs an ``AdminContext``, and the columns are named
one by one. No table with a token or a session is asked, and none with code.

Nothing here locks or changes anything. ``now`` is always ``database_now`` of the same
transaction: days and months are those the budget is counted in.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BindParameter, and_, bindparam, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AccountQuota,
    AppSettings,
    BudgetPeriod,
    BudgetPeriodKind,
    BudgetReservation,
    BudgetScope,
    Installation,
    Repository,
    ReservationStatus,
    User,
)
from app.models.app_settings import THE_ROW
from app.repositories.context import AdminContext, require_admin
from app.repositories.review_intake import accepted_reviews, start_of_day

MAX_PAGE_SIZE = 100
# One more than a page: the extra row answers "is there a next page?".
MAX_ROWS = MAX_PAGE_SIZE + 1


@dataclass(frozen=True)
class SwitchState:
    ai_enabled: bool
    sandbox_enabled: bool
    signups_enabled: bool
    # None: no emergency stop.
    stopped_at: datetime | None
    stop_reason: str | None


@dataclass(frozen=True)
class Spending:
    starts_on: date
    limit_usd: Decimal
    spent_usd: Decimal
    reserved_usd: Decimal


@dataclass(frozen=True)
class OpenReservation:
    id: int
    review_run_id: int | None
    status: str
    reserved_usd: Decimal
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class AccountRow:
    github_account_id: int
    account_login: str
    # None: nothing was set for it, the defaults count.
    reviews_per_day: int | None
    reviews_per_month: int | None
    reviews_today: int
    reviews_this_month: int
    # None: it had no call this month.
    spending: Spending | None


@dataclass(frozen=True)
class ApprovedRepository:
    repository_id: int
    full_name: str
    private: bool
    account_login: str


@dataclass(frozen=True)
class UserRow:
    id: int
    login: str
    created_at: datetime
    last_sign_in_at: datetime


async def database_now(session: AsyncSession, ctx: AdminContext) -> datetime:
    """The start of this transaction by the database's clock."""
    require_admin(ctx)
    return (await session.execute(select(func.now()))).scalar_one()


async def switch_state(session: AsyncSession, ctx: AdminContext) -> SwitchState | None:
    """``None``: the row is missing. Then nothing is allowed (``app_settings``)."""
    require_admin(ctx)
    found = await session.execute(
        select(
            AppSettings.ai_enabled,
            AppSettings.sandbox_enabled,
            AppSettings.signups_enabled,
            AppSettings.ai_emergency_stopped_at,
            AppSettings.ai_emergency_stop_reason,
        ).where(AppSettings.id == THE_ROW)
    )
    row = found.one_or_none()
    return None if row is None else SwitchState(*row)


async def global_spending(
    session: AsyncSession, ctx: AdminContext, period: BudgetPeriodKind, *, now: datetime
) -> Spending | None:
    """Of the day or the month of ``now``. ``None``: nothing was asked for yet."""
    require_admin(ctx)
    today = start_of_day(now).date()
    found = await session.execute(
        select(
            BudgetPeriod.starts_on,
            BudgetPeriod.limit_usd,
            BudgetPeriod.spent_usd,
            BudgetPeriod.reserved_usd,
        ).where(
            BudgetPeriod.scope == BudgetScope.GLOBAL,
            BudgetPeriod.period == period,
            BudgetPeriod.starts_on
            == (today if period is BudgetPeriodKind.DAY else today.replace(day=1)),
        )
    )
    row = found.one_or_none()
    return None if row is None else Spending(*row)


async def open_reservations(
    session: AsyncSession, ctx: AdminContext, *, limit: int, after_id: int | None = None
) -> list[OpenReservation]:
    """Money that is set aside right now, oldest first."""
    require_admin(ctx)
    _check(limit)
    statement = select(
        BudgetReservation.id,
        BudgetReservation.review_run_id,
        BudgetReservation.status,
        BudgetReservation.reserved_usd,
        BudgetReservation.created_at,
        BudgetReservation.expires_at,
    ).where(BudgetReservation.status.in_(_open_states()))
    if after_id is not None:
        statement = statement.where(BudgetReservation.id > after_id)
    rows = await session.execute(statement.order_by(BudgetReservation.id).limit(limit))
    return [OpenReservation(*row) for row in rows]


async def accounts(
    session: AsyncSession,
    ctx: AdminContext,
    *,
    now: datetime,
    limit: int,
    after_id: int | None = None,
    only: int | None = None,
) -> list[AccountRow]:
    """Every GitHub account that has or had an installation, by its id, with what it
    may use and what it did use. ``only``: this one."""
    require_admin(ctx)
    _check(limit)
    month = start_of_day(now).date().replace(day=1)
    # The newest installation knows the newest name of the account.
    known = (
        select(Installation.account_id, Installation.account_login)
        .ext(distinct_on(Installation.account_id))
        .order_by(Installation.account_id, Installation.id.desc())
    )
    if after_id is not None:
        known = known.where(Installation.account_id > after_id)
    if only is not None:
        known = known.where(Installation.account_id == only)
    page = known.limit(limit).subquery()
    rows = (
        await session.execute(
            select(
                page.c.account_id,
                page.c.account_login,
                AccountQuota.reviews_per_day,
                AccountQuota.reviews_per_month,
                BudgetPeriod.starts_on,
                BudgetPeriod.limit_usd,
                BudgetPeriod.spent_usd,
                BudgetPeriod.reserved_usd,
            )
            .outerjoin(
                AccountQuota, AccountQuota.github_account_id == page.c.account_id
            )
            .outerjoin(
                BudgetPeriod,
                and_(
                    BudgetPeriod.scope == BudgetScope.ACCOUNT,
                    BudgetPeriod.period == BudgetPeriodKind.MONTH,
                    BudgetPeriod.starts_on == month,
                    BudgetPeriod.github_account_id == page.c.account_id,
                ),
            )
            .order_by(page.c.account_id)
        )
    ).all()
    used = await _reviews_of(session, [row.account_id for row in rows], now)
    return [
        AccountRow(
            github_account_id=row.account_id,
            account_login=row.account_login,
            reviews_per_day=row.reviews_per_day,
            reviews_per_month=row.reviews_per_month,
            reviews_today=used[row.account_id][0],
            reviews_this_month=used[row.account_id][1],
            spending=(
                None
                if row.starts_on is None
                else Spending(
                    row.starts_on, row.limit_usd, row.spent_usd, row.reserved_usd
                )
            ),
        )
        for row in rows
    ]


async def _reviews_of(
    session: AsyncSession, account_ids: Sequence[int], now: datetime
) -> dict[int, tuple[int, int]]:
    """Today and this month, by THE rule of the quota. One question for each account
    of the page: a second way to count would one day count differently."""
    used = {}
    for account_id in account_ids:
        found = await session.execute(accepted_reviews(account_id, now))
        today, this_month = found.one()
        used[account_id] = (today, this_month)
    return used


async def sandbox_approvals(
    session: AsyncSession, ctx: AdminContext, *, limit: int, after_id: int | None = None
) -> list[ApprovedRepository]:
    """The repositories whose tests may run in the sandbox, by id."""
    require_admin(ctx)
    _check(limit)
    statement = (
        select(
            Repository.id,
            Repository.full_name,
            Repository.private,
            Installation.account_login,
        )
        .join(Installation, Installation.id == Repository.installation_id)
        .where(Repository.sandbox_approved.is_(True))
    )
    if after_id is not None:
        statement = statement.where(Repository.id > after_id)
    rows = await session.execute(statement.order_by(Repository.id).limit(limit))
    return [ApprovedRepository(*row) for row in rows]


async def users(
    session: AsyncSession, ctx: AdminContext, *, limit: int, after_id: int | None = None
) -> list[UserRow]:
    """Who signed in to CodeSage, by id. Four columns, on purpose."""
    require_admin(ctx)
    _check(limit)
    statement = select(
        User.id, User.github_login, User.created_at, User.last_login_at
    ).order_by(User.id)
    if after_id is not None:
        statement = statement.where(User.id > after_id)
    rows = await session.execute(statement.limit(limit))
    return [UserRow(*row) for row in rows]


def _open_states() -> BindParameter[list[str]]:
    # Written into the statement: only then can the partial index always be used
    # (see ``budgets.open_past_expiry``).
    return bindparam(
        "still_open",
        [ReservationStatus.RESERVED.value, ReservationStatus.DISPATCHED.value],
        expanding=True,
        literal_execute=True,
    )


def _check(limit: object) -> None:
    if type(limit) is not int or not 1 <= limit <= MAX_ROWS:
        raise ValueError("limit is out of range")
