"""What an administrator may change: switches, limits, quotas, sandbox approvals.

Every function needs an ``AdminContext``, locks the row it is about, and returns what
was there BEFORE. So of two changes at once the second one sees the first, and the
"old" value in the audit log is the true one. Nothing here commits, and nothing here
decides whether a change is allowed: that is ``app.services.admin_actions``.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AccountQuota,
    AppSettings,
    BudgetPeriod,
    BudgetPeriodKind,
    BudgetScope,
    Installation,
    Repository,
)
from app.models.app_settings import THE_ROW
from app.repositories.admin_reads import SwitchState
from app.repositories.context import AdminContext, require_admin
from app.repositories.reviews import reviews_allowed


class Switch(StrEnum):
    """The columns of ``app_settings`` that are simply on or off."""

    AI = "ai_enabled"
    SANDBOX = "sandbox_enabled"
    SIGNUPS = "signups_enabled"


@dataclass(frozen=True)
class SandboxCandidate:
    """A repository, held until the transaction ends, and what speaks for it."""

    private: bool
    removed: bool
    # The installation is neither suspended nor uninstalled.
    installed: bool
    # Consent for the current text, and switched on.
    reviews_allowed: bool
    sandbox_approved: bool


async def hold_switches(session: AsyncSession, ctx: AdminContext) -> SwitchState | None:
    """Lock the row, then read it. The budget locks it last, so whoever calls this
    takes no other lock afterwards."""
    require_admin(ctx)
    found = await session.execute(
        select(
            AppSettings.ai_enabled,
            AppSettings.sandbox_enabled,
            AppSettings.signups_enabled,
            AppSettings.ai_emergency_stopped_at,
            AppSettings.ai_emergency_stop_reason,
        )
        .where(AppSettings.id == THE_ROW)
        .with_for_update()
    )
    row = found.one_or_none()
    return None if row is None else SwitchState(*row)


async def set_switch(
    session: AsyncSession, ctx: AdminContext, switch: Switch, *, on: bool
) -> None:
    require_admin(ctx)
    await session.execute(
        update(AppSettings).where(AppSettings.id == THE_ROW).values({switch.value: on})
    )


async def set_emergency_stop(
    session: AsyncSession, ctx: AdminContext, *, reason: str | None
) -> None:
    """``None`` lifts it. The database fills in and clears the time."""
    require_admin(ctx)
    await session.execute(
        update(AppSettings)
        .where(AppSettings.id == THE_ROW)
        .values(
            ai_emergency_stop=reason is not None,
            ai_emergency_stop_reason=reason,
        )
    )


async def hold_limit(
    session: AsyncSession,
    ctx: AdminContext,
    period: BudgetPeriodKind,
    starts_on: date,
    *,
    github_account_id: int | None,
    default: Decimal,
) -> tuple[int, Decimal]:
    """The row of this period and its limit. A missing one starts with ``default``,
    as it would with the next call."""
    require_admin(ctx)
    scope = BudgetScope.GLOBAL if github_account_id is None else BudgetScope.ACCOUNT
    await session.execute(
        insert(BudgetPeriod)
        .values(
            scope=scope,
            period=period,
            starts_on=starts_on,
            github_account_id=github_account_id,
            limit_usd=default,
        )
        # The rule is NULLS NOT DISTINCT: it holds for the global rows too.
        .on_conflict_do_nothing(
            constraint="uq_budget_periods_scope_period_starts_on_account"
        )
    )
    found = await session.execute(
        select(BudgetPeriod.id, BudgetPeriod.limit_usd)
        .where(
            BudgetPeriod.scope == scope,
            BudgetPeriod.period == period,
            BudgetPeriod.starts_on == starts_on,
            BudgetPeriod.github_account_id.is_not_distinct_from(github_account_id),
        )
        .with_for_update(key_share=True)
    )
    row = found.one()
    return row.id, row.limit_usd


async def lower_limit(
    session: AsyncSession, ctx: AdminContext, period_id: int, limit: Decimal
) -> None:
    """The database refuses to raise one (``budget_periods_guard``)."""
    require_admin(ctx)
    await session.execute(
        update(BudgetPeriod).where(BudgetPeriod.id == period_id).values(limit_usd=limit)
    )


async def account_is_known(
    session: AsyncSession, ctx: AdminContext, github_account_id: int
) -> bool:
    require_admin(ctx)
    found = await session.execute(
        select(Installation.id)
        .where(Installation.account_id == github_account_id)
        .limit(1)
    )
    return found.first() is not None


async def hold_quota(
    session: AsyncSession,
    ctx: AdminContext,
    github_account_id: int,
    *,
    default: tuple[int, int],
) -> tuple[tuple[int, int], bool]:
    """Reviews per day and month, and whether this is its first quota.

    An account without a quota of its own gets the default as one: there has to be a
    row that can be locked.
    """
    require_admin(ctx)
    per_day, per_month = default
    created = await session.execute(
        insert(AccountQuota)
        .values(
            github_account_id=github_account_id,
            reviews_per_day=per_day,
            reviews_per_month=per_month,
        )
        .on_conflict_do_nothing(index_elements=[AccountQuota.github_account_id])
        .returning(AccountQuota.github_account_id)
    )
    is_first = created.first() is not None
    found = await session.execute(
        select(AccountQuota.reviews_per_day, AccountQuota.reviews_per_month)
        .where(AccountQuota.github_account_id == github_account_id)
        .with_for_update()
    )
    row = found.one()
    return (row.reviews_per_day, row.reviews_per_month), is_first


async def set_quota(
    session: AsyncSession,
    ctx: AdminContext,
    github_account_id: int,
    *,
    per_day: int,
    per_month: int,
) -> None:
    require_admin(ctx)
    await session.execute(
        update(AccountQuota)
        .where(AccountQuota.github_account_id == github_account_id)
        .values(reviews_per_day=per_day, reviews_per_month=per_month)
    )


async def repository_exists(
    session: AsyncSession, ctx: AdminContext, repository_id: int
) -> bool:
    require_admin(ctx)
    found = await session.execute(
        select(Repository.id).where(Repository.id == repository_id)
    )
    return found.first() is not None


async def hold_for_approval(
    session: AsyncSession,
    ctx: AdminContext,
    repository_id: int,
    *,
    current_version: str,
) -> SandboxCandidate | None:
    """``None``: an installation event is changing it right now.

    First the installation, then the repository, and without waiting: the order and
    the rule of ``reviews.enable_reviews``. So an event that ends the approval (S5)
    comes completely before this or completely after it, never in between.
    """
    require_admin(ctx)
    installation = await session.execute(
        select(Installation.id, Installation.suspended_at, Installation.uninstalled_at)
        .join(Repository, Repository.installation_id == Installation.id)
        .where(Repository.id == repository_id)
        .with_for_update(read=True, skip_locked=True, of=Installation)
    )
    place = installation.one_or_none()
    if place is None:
        return None
    locked = await session.execute(
        select(Repository.id)
        .where(Repository.id == repository_id, Repository.installation_id == place.id)
        .with_for_update(key_share=True, skip_locked=True)
    )
    if locked.first() is None:
        return None
    # A new statement: it sees what was committed before the locks were taken.
    found = await session.execute(
        select(
            Repository.private,
            Repository.removed_at,
            reviews_allowed(current_version).label("reviews_allowed"),
            Repository.sandbox_approved,
        ).where(Repository.id == repository_id)
    )
    row = found.one()
    return SandboxCandidate(
        private=row.private,
        removed=row.removed_at is not None,
        installed=place.suspended_at is None and place.uninstalled_at is None,
        reviews_allowed=row.reviews_allowed,
        sandbox_approved=row.sandbox_approved,
    )


async def hold_approval(
    session: AsyncSession, ctx: AdminContext, repository_id: int
) -> bool | None:
    """Whether it is approved. ``None``: no such repository. Waits for its turn:
    taking an approval back must not be refused."""
    require_admin(ctx)
    found = await session.execute(
        select(Repository.sandbox_approved)
        .where(Repository.id == repository_id)
        .with_for_update(key_share=True)
    )
    return found.scalar_one_or_none()


async def set_approval(
    session: AsyncSession, ctx: AdminContext, repository_id: int, *, approved: bool
) -> None:
    require_admin(ctx)
    await session.execute(
        update(Repository)
        .where(Repository.id == repository_id)
        .values(sandbox_approved=approved, updated_at=func.now())
    )
