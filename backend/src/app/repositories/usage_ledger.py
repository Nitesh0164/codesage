"""Queries for ``usage_ledger``, and the tokens a review run has used.

The tokens are not in the ledger. They are in the reservations, which exist
before a call and not only after it: a call that is under way has to count.

Nothing here commits.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import case, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import ReasoningEffort
from app.models import (
    BudgetReservation,
    LlmOutcome,
    LlmTask,
    ReservationStatus,
    ReviewRun,
    UsageEntry,
)
from app.models.usage_ledger import LlmProvider
from app.repositories.context import RepoGrant, SystemContext, require_grant
from app.repositories.review_runs import runs_of_grant

_COST_NOTHING = (ReservationStatus.RELEASED, ReservationStatus.NOT_CHARGED)


# Only set aside, or given back: no request was sent.
_NEVER_SENT = (ReservationStatus.RESERVED, ReservationStatus.RELEASED)
_COST_KNOWN = (ReservationStatus.SETTLED, ReservationStatus.NOT_CHARGED)


@dataclass(frozen=True)
class CallUsage:
    """One call, for the people who may read the repository.

    What is None is not known: how it went while it is under way, the tokens of a
    simulated answer, the cost before the reservation is closed."""

    at: datetime
    simulated: bool
    outcome: str | None
    task: str | None
    model: str | None
    reasoning_effort: str | None
    duration_ms: int | None
    input_tokens: int | None
    cached_input_tokens: int | None
    output_tokens: int | None
    cost_usd: Decimal | None
    # False: nobody knows what it did cost, so the most it can be was charged.
    cost_is_exact: bool


@dataclass(frozen=True)
class RunTokens:
    input_tokens: int
    output_tokens: int


async def lock_run_tokens(
    session: AsyncSession, ctx: SystemContext, review_run_id: int
) -> None:
    """Wait until nobody else is counting the tokens of this run.

    Held until the caller's transaction ends. An advisory lock and not the row
    of the run: the reservation is made in another transaction, and whoever
    changes the run must not be able to block that one.
    """
    _require(ctx)
    key = func.hashtextextended(f"codesage:run_tokens:{review_run_id}", 0)
    await session.execute(select(func.pg_advisory_xact_lock(key)))


async def tokens_of_run(
    session: AsyncSession, ctx: SystemContext, review_run_id: int
) -> RunTokens:
    """What the real calls of a run used, or can still have used.

    Known usage counts as it is. A call that is under way, or of which nobody
    knows what it used, counts with everything that was reserved for it.
    """
    _require(ctx)
    settled = BudgetReservation.status == ReservationStatus.SETTLED
    found = await session.execute(
        select(
            func.coalesce(
                func.sum(
                    case(
                        (settled, BudgetReservation.used_input_tokens),
                        else_=BudgetReservation.input_tokens,
                    )
                ),
                literal(0),
            ),
            func.coalesce(
                func.sum(
                    case(
                        (settled, BudgetReservation.used_output_tokens),
                        else_=BudgetReservation.max_output_tokens,
                    )
                ),
                literal(0),
            ),
        ).where(
            BudgetReservation.review_run_id == review_run_id,
            BudgetReservation.status.not_in(_COST_NOTHING),
        )
    )
    used_input, used_output = found.one()
    return RunTokens(int(used_input), int(used_output))


async def add_entry(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    reservation_id: int | None,
    repository_id: int,
    review_run_id: int,
    provider: LlmProvider,
    model: str,
    task: LlmTask,
    reasoning_effort: ReasoningEffort,
    outcome: LlmOutcome,
    http_status: int | None,
    duration_ms: int,
) -> None:
    """One call, after it is over. A second row for the same reservation is
    refused by the database."""
    _require(ctx)
    session.add(
        UsageEntry(
            reservation_id=reservation_id,
            repository_id=repository_id,
            review_run_id=review_run_id,
            provider=provider,
            model=model,
            task=task,
            reasoning_effort=reasoning_effort,
            outcome=outcome,
            http_status=http_status,
            duration_ms=duration_ms,
        )
    )
    await session.flush()


async def charged_usd(
    session: AsyncSession, ctx: SystemContext, reservation_id: int
) -> Decimal | None:
    """What a call was charged. None: not closed yet."""
    _require(ctx)
    found: Decimal | None = await session.scalar(
        select(BudgetReservation.charged_usd).where(
            BudgetReservation.id == reservation_id
        )
    )
    return found


async def a_model_answered(
    session: AsyncSession, ctx: SystemContext, review_run_id: int
) -> bool:
    """Whether a real model was asked in this run and answered, and no stand-in did."""
    _require(ctx)
    found = await session.execute(
        select(
            func.count().filter(
                UsageEntry.provider == LlmProvider.OPENAI.value,
                UsageEntry.outcome == LlmOutcome.ANSWERED.value,
            ),
            func.count().filter(UsageEntry.provider == LlmProvider.FAKE.value),
        ).where(UsageEntry.review_run_id == review_run_id)
    )
    real, simulated = found.one()
    return bool(real > 0 and simulated == 0)


# --- For a user -------------------------------------------------------------------


async def list_calls(
    session: AsyncSession, ctx: RepoGrant, run_id: int
) -> list[CallUsage]:
    """The calls of one run of the grant's repository, oldest first.

    The real ones come from the reservations: a call under way, and one whose entry
    in the ledger could not be written, cost money as well."""
    grant = require_grant(session, ctx)
    run = runs_of_grant(grant).where(ReviewRun.id == run_id)
    real = await session.execute(
        run.join(BudgetReservation, BudgetReservation.review_run_id == ReviewRun.id)
        .outerjoin(UsageEntry, UsageEntry.reservation_id == BudgetReservation.id)
        .where(BudgetReservation.status.not_in(_NEVER_SENT))
        .with_only_columns(BudgetReservation, UsageEntry)
        .order_by(BudgetReservation.id)
    )
    simulated = await session.execute(
        run.join(UsageEntry, UsageEntry.review_run_id == ReviewRun.id)
        .where(UsageEntry.reservation_id.is_(None))
        .with_only_columns(UsageEntry)
        .order_by(UsageEntry.id)
    )
    calls = [_real(reservation, entry) for reservation, entry in real]
    calls += [_simulated(entry) for entry in simulated.scalars()]
    # Stable: of two with the same time the first stays first.
    return sorted(calls, key=lambda call: call.at)


def _simulated(entry: UsageEntry) -> CallUsage:
    return CallUsage(
        at=entry.created_at,
        simulated=True,
        outcome=entry.outcome,
        task=entry.task,
        model=entry.model,
        reasoning_effort=entry.reasoning_effort,
        duration_ms=entry.duration_ms,
        input_tokens=None,
        cached_input_tokens=None,
        output_tokens=None,
        cost_usd=Decimal(0),
        cost_is_exact=True,
    )


def _real(reservation: BudgetReservation, entry: UsageEntry | None) -> CallUsage:
    return CallUsage(
        # Every one that was sent has the first of the two.
        at=reservation.dispatched_at or reservation.created_at,
        simulated=False,
        outcome=entry.outcome if entry else None,
        task=entry.task if entry else None,
        model=entry.model if entry else None,
        reasoning_effort=entry.reasoning_effort if entry else None,
        duration_ms=entry.duration_ms if entry else None,
        input_tokens=reservation.used_input_tokens,
        cached_input_tokens=reservation.used_cached_input_tokens,
        output_tokens=reservation.used_output_tokens,
        cost_usd=reservation.charged_usd,
        cost_is_exact=reservation.status in _COST_KNOWN,
    )


def _require(ctx: object) -> None:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
