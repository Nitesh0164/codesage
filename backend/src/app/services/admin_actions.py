"""What an administrator can change, and when it is refused.

Every change does three things in ONE transaction: lock and read what is there, change
it, and write the ``audit_log`` row with the old and the new value. So there is a row
exactly if there was a change. (The request itself has its own row, written before by
``AdminService.authorize``: it also shows attempts that were refused.) What is already
as wanted is no change and has no such row.

**Off is always possible, on has conditions.** Switching something off needs the
database and nothing else, neither GitHub nor Redis. Switching AI on needs everything a
call will need: no emergency stop, a price that covers the longest call, and something
left of the day and the month. It does not make calls real: that is OPENAI_LIVE in the
environment, which nobody changes here.

**An emergency stop is lifted in two steps.** First AI is switched off, then the stop
is lifted, then AI can be switched on again, with the conditions above. Lifting
alone never starts anything. And it lifts the stop that was SHOWN (by its time), not a
newer one. What CodeSage itself finds wrong with the money during a stop
counts as a newer one.

**Limits only go down.** The database refuses to raise the limit of a day or month that
has begun, and the next one starts with the settings. So the settings are the ceiling.

**The sandbox** takes private repositories only, and only while reviews may run
there: what ends the consent ends the approval (S5), so without one there is
nothing to approve. "Private" is what GitHub last told us, and that can be old: nobody
asks GitHub here. Before anything of the repository is run it is asked, and if it says
"public" this approval ends (``app.services.sandbox_runs``).
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock, utc_now
from app.core.config import MAX_REVIEW_QUOTA, Settings
from app.core.errors import ConflictError, NotFoundError, ServiceUnavailableError
from app.models import BudgetPeriodKind
from app.repositories import admin_changes, admin_reads, audit_log
from app.repositories.admin_changes import Switch
from app.repositories.admin_reads import SwitchState
from app.repositories.context import AdminContext
from app.services.admin_views import DefaultLimits
from app.services.consents import RequestRecord
from app.services.model_prices import PriceUnavailableError, usable_price

log = structlog.get_logger(__name__)

__all__ = [
    "AdminActions",
    "BudgetPeriodKind",
    "Switch",
    "usd_text",
]

STOP_REASON = "switched on by an administrator"

_SWITCH_ACTIONS = {
    Switch.AI: "admin.ai_switch.changed",
    Switch.SANDBOX: "admin.sandbox_switch.changed",
    Switch.SIGNUPS: "admin.signups_switch.changed",
}
ACCOUNT_TARGET = "github_account"


class EmergencyStopError(ConflictError):
    code = "emergency_stop"
    default_message = "The emergency stop is on. Lift it first."


class StopChangedError(ConflictError):
    code = "stop_changed"
    default_message = "This is not the emergency stop that is on now."


class AiStillOnError(ConflictError):
    code = "ai_still_on"
    default_message = "Switch AI off before lifting the emergency stop."


class NoPriceError(ConflictError):
    code = "no_price"
    default_message = "The model has no price that covers the longest call."


class BudgetUsedUpError(ConflictError):
    code = "budget_used_up"
    default_message = "Nothing is left of the budget of this day or month."


class LimitOnlyLowerError(ConflictError):
    code = "limit_only_lower"
    default_message = "A limit can only be lowered."


class NotForSandboxError(ConflictError):
    code = "not_for_sandbox"
    default_message = "Only a private repository that is reviewed can be approved."


class RepositoryBusyError(ConflictError):
    code = "repository_busy"
    default_message = "The repository is being changed right now. Try again."


@dataclass(frozen=True)
class _Change:
    """Old and new value in the fixed forms the audit log takes."""

    action: str
    old: str
    new: str
    target: tuple[str, int] | None = None


class AdminActions:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        *,
        text_version: str,
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        self._settings = settings
        self._text_version = text_version
        self._clock = clock
        self._defaults = DefaultLimits.of(settings)

    # --- Switches ---------------------------------------------------------------------

    async def set_switch(
        self, admin: AdminContext, request: RequestRecord, switch: Switch, *, on: bool
    ) -> None:
        async with self._sessions() as session, session.begin():
            now = await admin_reads.database_now(session, admin)
            state = await self._hold_switches(session, admin)
            was = {
                Switch.AI: state.ai_enabled,
                Switch.SANDBOX: state.sandbox_enabled,
                Switch.SIGNUPS: state.signups_enabled,
            }[switch]
            if was is on:
                return
            if on and switch is Switch.AI:
                await self._require_ready(session, admin, state, now)
            await admin_changes.set_switch(session, admin, switch, on=on)
            change = _Change(_SWITCH_ACTIONS[switch], _on_off(was), _on_off(on))
            await self._record(session, admin, request, change)

    async def stop(self, admin: AdminContext, request: RequestRecord) -> None:
        """The red button. One that is on already keeps its time and reason."""
        async with self._sessions() as session, session.begin():
            state = await self._hold_switches(session, admin)
            if state.stopped_at is not None:
                return
            await admin_changes.set_emergency_stop(session, admin, reason=STOP_REASON)
            change = _Change("admin.emergency_stop.changed", "off", "on")
            await self._record(session, admin, request, change)

    async def lift_stop(
        self, admin: AdminContext, request: RequestRecord, *, shown: datetime
    ) -> None:
        """``shown``: the time of the stop the administrator saw."""
        async with self._sessions() as session, session.begin():
            state = await self._hold_switches(session, admin)
            if state.stopped_at != shown:
                raise StopChangedError()
            if state.ai_enabled:
                raise AiStillOnError()
            await admin_changes.set_emergency_stop(session, admin, reason=None)
            change = _Change("admin.emergency_stop.changed", "on", "off")
            await self._record(session, admin, request, change)

    async def _hold_switches(
        self, session: AsyncSession, admin: AdminContext
    ) -> SwitchState:
        state = await admin_changes.hold_switches(session, admin)
        if state is None:
            raise ServiceUnavailableError("The switches are missing.")
        return state

    async def _require_ready(
        self,
        session: AsyncSession,
        admin: AdminContext,
        state: SwitchState,
        now: datetime,
    ) -> None:
        if state.stopped_at is not None:
            raise EmergencyStopError()
        try:
            price = await usable_price(session, self._settings.llm_model, now=now)
        except PriceUnavailableError:
            price = None
        if (
            price is None
            or price.max_input_tokens < self._settings.llm_max_input_tokens_per_call
        ):
            raise NoPriceError()
        for kind in (BudgetPeriodKind.DAY, BudgetPeriodKind.MONTH):
            spending = await admin_reads.global_spending(session, admin, kind, now=now)
            # Without a row nothing was spent yet.
            if spending is not None and (
                spending.spent_usd + spending.reserved_usd >= spending.limit_usd
            ):
                raise BudgetUsedUpError()

    # --- Limits -----------------------------------------------------------------------

    async def lower_global_limit(
        self,
        admin: AdminContext,
        request: RequestRecord,
        kind: BudgetPeriodKind,
        limit: Decimal,
    ) -> None:
        """Of the present day or month."""
        is_day = kind is BudgetPeriodKind.DAY
        await self._lower(
            admin,
            request,
            kind,
            limit,
            default=(
                self._defaults.global_day if is_day else self._defaults.global_month
            ),
            action=f"admin.{kind.value}_limit.changed",
        )

    async def lower_account_limit(
        self,
        admin: AdminContext,
        request: RequestRecord,
        github_account_id: int,
        limit: Decimal,
    ) -> None:
        """Of the present month."""
        await self._lower(
            admin,
            request,
            BudgetPeriodKind.MONTH,
            limit,
            default=self._defaults.account_month,
            action="admin.account_limit.changed",
            account=github_account_id,
        )

    async def _lower(
        self,
        admin: AdminContext,
        request: RequestRecord,
        kind: BudgetPeriodKind,
        limit: Decimal,
        *,
        default: Decimal,
        action: str,
        account: int | None = None,
    ) -> None:
        async with self._sessions() as session, session.begin():
            if account is not None:
                await self._require_account(session, admin, account)
            now = await admin_reads.database_now(session, admin)
            period_id, was = await admin_changes.hold_limit(
                session,
                admin,
                kind,
                _START[kind](now.date()),
                github_account_id=account,
                default=default,
            )
            if limit > was:
                raise LimitOnlyLowerError()
            if limit == was:
                return
            await admin_changes.lower_limit(session, admin, period_id, limit)
            target = None if account is None else (ACCOUNT_TARGET, account)
            change = _Change(action, usd_text(was), usd_text(limit), target)
            await self._record(session, admin, request, change)

    async def set_quota(
        self,
        admin: AdminContext,
        request: RequestRecord,
        github_account_id: int,
        *,
        per_day: int,
        per_month: int,
    ) -> None:
        if not 0 <= per_day <= per_month <= MAX_REVIEW_QUOTA:
            raise ValueError("not a quota")
        default = (
            self._settings.quota_reviews_per_day,
            self._settings.quota_reviews_per_month,
        )
        async with self._sessions() as session, session.begin():
            await self._require_account(session, admin, github_account_id)
            was, is_first = await admin_changes.hold_quota(
                session, admin, github_account_id, default=default
            )
            # The default, set as a quota of its own, is a change: it no longer follows
            # the settings.
            if was == (per_day, per_month) and not is_first:
                return
            await admin_changes.set_quota(
                session, admin, github_account_id, per_day=per_day, per_month=per_month
            )
            change = _Change(
                "admin.quota.changed",
                f"{was[0]}/{was[1]}",
                f"{per_day}/{per_month}",
                (ACCOUNT_TARGET, github_account_id),
            )
            await self._record(session, admin, request, change)

    async def _require_account(
        self, session: AsyncSession, admin: AdminContext, github_account_id: int
    ) -> None:
        if not await admin_changes.account_is_known(session, admin, github_account_id):
            raise NotFoundError()

    # --- Sandbox ----------------------------------------------------------------------

    async def set_approval(
        self,
        admin: AdminContext,
        request: RequestRecord,
        repository_id: int,
        *,
        approved: bool,
    ) -> None:
        """Whether the tests of this repository may run in the sandbox."""
        async with self._sessions() as session, session.begin():
            if approved:
                was = await self._require_candidate(session, admin, repository_id)
            else:
                held = await admin_changes.hold_approval(session, admin, repository_id)
                if held is None:
                    raise NotFoundError()
                was = held
            if was is approved:
                return
            await admin_changes.set_approval(
                session, admin, repository_id, approved=approved
            )
            change = _Change(
                "admin.sandbox_approval.changed",
                _on_off(was),
                _on_off(approved),
                (audit_log.REPOSITORY_TARGET, repository_id),
            )
            await self._record(session, admin, request, change)

    async def _require_candidate(
        self, session: AsyncSession, admin: AdminContext, repository_id: int
    ) -> bool:
        if not await admin_changes.repository_exists(session, admin, repository_id):
            raise NotFoundError()
        found = await admin_changes.hold_for_approval(
            session, admin, repository_id, current_version=self._text_version
        )
        if found is None:
            raise RepositoryBusyError()
        if (
            not found.private
            or found.removed
            or not found.installed
            or not found.reviews_allowed
        ):
            raise NotForSandboxError()
        return found.sandbox_approved

    # --- The record -------------------------------------------------------------------

    async def _record(
        self,
        session: AsyncSession,
        admin: AdminContext,
        request: RequestRecord,
        change: _Change,
    ) -> None:
        """In the transaction of the change: if this fails, the change is undone."""
        target_type, target_id = change.target or (None, None)
        audit_id = await audit_log.add_entry(
            session,
            admin,
            action=change.action,
            method=request.method,
            route=request.route,
            request_id=request.request_id,
            now=self._clock(),
            target_type=target_type,
            target_id=target_id,
            old_value=change.old,
            new_value=change.new,
        )
        log.warning(
            "admin_change",
            user_id=admin.user_id,
            action=change.action,
            audit_id=audit_id,
        )


_START: dict[BudgetPeriodKind, Callable[[date], date]] = {
    BudgetPeriodKind.DAY: lambda today: today,
    BudgetPeriodKind.MONTH: lambda today: today.replace(day=1),
}


def _on_off(value: bool) -> str:
    return "on" if value else "off"


def usd_text(amount: Decimal) -> str:
    """Exact, with all eight places: ``0.40000000``."""
    return f"{amount:.8f}"
