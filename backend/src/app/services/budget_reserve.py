"""Before a call: set the money aside, then get the permission to send.

    gate = BudgetGate(session_factory, limits=limits)
    reserved = await gate.reserve(...)          # Reserved or Refusal
    answer = await gate.dispatch(reserved.reservation_id)
    # only after Dispatch.GO, and only once: send

Two transactions, because they answer two questions. ``reserve`` asks whether
the worst case fits into the budgets. ``dispatch`` writes down that the request
is about to leave, and that is committed BEFORE it leaves: after a crash,
"never sent" and "maybe sent" can be told apart.

**One GO is one request.** Whoever gets ``Dispatch.GO`` sends at most once and
never repeats it, whatever comes back. Any other answer, and any exception,
means: do not send.

Nothing here tries again. A race is lost as a refusal, and the caller decides.

What is NOT decided here: ``ai_enabled``, ``OPENAI_LIVE`` and the consent of
the repository. The client that makes the calls asks for those (4.3).
"""

from decimal import Decimal

import structlog
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.money import worst_case_usd
from app.repositories.app_settings import read_switches
from app.repositories.budget_reserve import (
    add_reservation,
    database_now,
    mark_dispatched,
    paying_account,
    set_aside,
)
from app.repositories.budgets import BudgetLimits, open_periods
from app.repositories.review_runs import is_run_of
from app.services.budget import (
    BUDGET,
    RESERVATION_TTL,
    Dispatch,
    Refusal,
    Reserved,
    UnsavedAnswers,
)
from app.services.model_prices import PriceUnavailableError, usable_price

log = structlog.get_logger(__name__)

# What the triggers say (migration 0012) when the world changed between our
# question and our change. Word for word: everything else is a fault, and a
# fault must not look like a refusal.
_STOPPED = "budget_reservations: the emergency stop is on"
_LOST_RESERVE = {
    _STOPPED: Refusal.EMERGENCY_STOP,
    "budget_reservations: not the price in force": Refusal.TRY_AGAIN,
    "budget_reservations: not the periods of today": Refusal.TRY_AGAIN,
}
_LOST_DISPATCH = {
    _STOPPED: Dispatch.EMERGENCY_STOP,
    "budget_reservations: expired, cannot be sent any more": Dispatch.EXPIRED,
}


class BudgetGate:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        limits: BudgetLimits,
        unsaved: UnsavedAnswers,
    ) -> None:
        self._sessions = session_factory
        self._limits = limits
        # The one of this process's settler.
        self._unsaved = unsaved

    async def reserve(
        self,
        *,
        repository_id: int,
        model: str,
        input_tokens: int,
        max_output_tokens: int,
        review_run_id: int | None = None,
    ) -> Reserved | Refusal:
        """Set the worst case of one call aside, in all three budgets or none.

        There is no parameter for the account, on purpose: it is looked up
        from the repository, so one account can never pay for another.

        Raises ``InvalidAmountError`` for impossible numbers of tokens: a
        mistake in the program, not a state of the budget.
        """
        try:
            async with self._sessions() as session:
                answer = await self._reserve(
                    session,
                    repository_id=repository_id,
                    model=model,
                    input_tokens=input_tokens,
                    max_output_tokens=max_output_tokens,
                    review_run_id=review_run_id,
                )
                # Without the commit, closing the session rolls everything
                # back: also what was already taken from the first budgets.
                if isinstance(answer, Reserved):
                    await session.commit()
        except IntegrityError as error:
            lost = _LOST_RESERVE.get(_database_message(error))
            if lost is None:
                raise
            answer = lost
        if isinstance(answer, Reserved):
            log.info(
                "budget_reserved",
                reservation_id=answer.reservation_id,
                repository_id=repository_id,
                review_run_id=review_run_id,
                amount_usd=str(answer.amount_usd),
            )
        else:
            log.warning(
                "budget_refused",
                reason=answer.value,
                repository_id=repository_id,
                review_run_id=review_run_id,
            )
        return answer

    async def _reserve(
        self,
        session: AsyncSession,
        *,
        repository_id: int,
        model: str,
        input_tokens: int,
        max_output_tokens: int,
        review_run_id: int | None,
    ) -> Reserved | Refusal:
        if self._unsaved:
            return Refusal.UNSAVED_ANSWER
        # First, and the only clock used below.
        now = await database_now(session, BUDGET)
        # Asked early for a clear answer. The trigger asks again at the end.
        if (await read_switches(session, BUDGET)).ai_emergency_stop:
            return Refusal.EMERGENCY_STOP
        if review_run_id is not None and not await is_run_of(
            session, BUDGET, review_run_id, repository_id
        ):
            return Refusal.WRONG_RUN
        account_id = await paying_account(session, BUDGET, repository_id)
        if account_id is None:
            return Refusal.NO_ACCOUNT
        try:
            price = await usable_price(session, model, now=now)
        except PriceUnavailableError:
            return Refusal.NO_PRICE
        if input_tokens > price.max_input_tokens:
            return Refusal.PRICE_DOES_NOT_COVER
        amount: Decimal = worst_case_usd(
            price.rates, input_tokens=input_tokens, output_tokens=max_output_tokens
        )

        periods = await open_periods(session, BUDGET, account_id, self._limits, now=now)
        # Always in this order. Two calls that lock the same rows in different
        # orders would wait for each other for ever.
        for period, exhausted in (
            (periods.global_month, Refusal.GLOBAL_MONTH),
            (periods.global_day, Refusal.GLOBAL_DAY),
            (periods.account_month, Refusal.ACCOUNT_MONTH),
        ):
            if not await set_aside(session, BUDGET, period.id, amount):
                return exhausted

        expires_at = now + RESERVATION_TTL
        reservation_id = await add_reservation(
            session,
            BUDGET,
            review_run_id=review_run_id,
            model_price_id=price.id,
            periods=periods,
            input_tokens=input_tokens,
            max_output_tokens=max_output_tokens,
            reserved_usd=amount,
            expires_at=expires_at,
        )
        return Reserved(
            reservation_id=reservation_id, amount_usd=amount, expires_at=expires_at
        )

    async def dispatch(self, reservation_id: int) -> Dispatch:
        """Ask for the permission to send the request of this reservation.

        ``Dispatch.GO`` is given once per reservation, after the COMMIT has
        returned. The caller sends at most ONE request for it and never
        repeats it; a second attempt needs a second reservation.

        An exception means: do NOT send. If the connection broke during the
        COMMIT nobody knows whether it counted. Then the reservation may stand
        as sent although nothing was, and is charged in full later. The other
        way round, money could be spent that is on no record.
        """
        try:
            async with self._sessions() as session:
                moved = await mark_dispatched(session, BUDGET, reservation_id)
                # Asked here and not earlier: another job of this process may
                # have failed to store its answer while this one waited.
                kept = bool(self._unsaved)
                if not kept:
                    await session.commit()
            if kept:
                answer = Dispatch.UNSAVED_ANSWER
            else:
                answer = Dispatch.GO if moved else Dispatch.NOT_RESERVED
        except IntegrityError as error:
            lost = _LOST_DISPATCH.get(_database_message(error))
            if lost is None:
                raise
            answer = lost
        if answer is Dispatch.GO:
            log.info("budget_dispatched", reservation_id=reservation_id)
        else:
            log.warning(
                "budget_dispatch_refused",
                reservation_id=reservation_id,
                reason=answer.value,
            )
        return answer


def _database_message(error: IntegrityError) -> str:
    """The bare message of PostgreSQL; "" if there is none.

    SQLAlchemy and its adapter both wrap the error of the driver and put
    their own words around the message. The original is the cause.
    """
    message = getattr(error.orig.__cause__, "message", None) if error.orig else None
    return message if isinstance(message, str) else ""
