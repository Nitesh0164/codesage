"""Closing reservations: what a call did cost, or the proof that it cost nothing.

    settle                  it finished: the real cost, from the reported tokens
    not_charged             proof that the request never left: nothing
    charge_in_full          nobody knows what happened: the whole reservation
    charge_unusable_usage   the reported tokens cannot be true: the same, and stop
    release                 it was never sent: nothing
    clean_up                whatever nobody closed

**In doubt CodeSage counts too much, never too little.** An error of the
provider, a timeout and a crash all count as the worst case.

Each reservation is closed in one transaction: first its lock, then its three
periods, then its state, and the emergency stop last of all. At COMMIT the
database checks that the books balance, and stops if more was used than was
reserved (migration 0012).
If the database fails, nothing has changed: the reservation stays open and the
clean-up counts it in full later. That would be too little for a call that did
cost more, so an ANSWER that could not be stored is kept (``UnsavedAnswers``)
and stored as soon as possible (``store_unsaved``). Storing twice is harmless,
and nothing is ever sent again.

**A closed reservation stays closed.** An answer that comes after the clean-up
charged it in full changes no amount. If that answer shows that MORE was spent
than is on record, the record cannot be put right any more, so the emergency
stop is pulled and a person has to look.
"""

import contextlib
from dataclasses import dataclass
from decimal import Decimal

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.money import TokenUsage, actual_usd
from app.core.no_contact import NoContactProof
from app.models import ReservationStatus
from app.repositories import budget_settle as rows
from app.repositories.app_settings import pull_emergency_stop
from app.services.budget import (
    BUDGET,
    DISPATCHED_GRACE,
    CleanUp,
    Closed,
    UnsavedAnswers,
)

log = structlog.get_logger(__name__)

# One run of the clean-up closes at most this many. The next one goes on.
MAX_CLOSED_PER_RUN = 100

_NOTHING = Decimal(0)
_OPEN = (ReservationStatus.RESERVED, ReservationStatus.DISPATCHED)


@dataclass(frozen=True)
class _Cost:
    usd: Decimal
    # The input was longer than the price is for. The real price is higher,
    # so ``usd`` is only the least it can have been.
    beyond_the_price: bool
    # More was used than reserved, in money or in tokens, or it is beyond the
    # price. The same rule as in the database (``budget_reservations_overrun``).
    above_reservation: bool


class BudgetSettler:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        unsaved: UnsavedAnswers,
    ) -> None:
        self._sessions = session_factory
        # The one of this process's gate.
        self._unsaved = unsaved

    async def settle(self, reservation_id: int, usage: TokenUsage) -> Closed:
        """The call was answered, and the answer says what it used.

        If it does not say, that is ``charge_in_full``; if what it says cannot
        be true (``InvalidUsageError``), ``charge_unusable_usage``.
        """
        try:
            async with self._sessions() as session, session.begin():
                row = await rows.lock_reservation(session, BUDGET, reservation_id)
                late = (
                    row is not None and row.status is not ReservationStatus.DISPATCHED
                )
                if row is None:
                    result = await self._answer_without_record(session, reservation_id)
                elif row.status is not ReservationStatus.DISPATCHED:
                    result = await self._late_answer(session, row, usage)
                else:
                    result = await self._charge(session, row, usage)
        except BaseException:
            # Also a cancelled job: the answer is known and must not get lost.
            self._keep(reservation_id, usage)
            raise
        self._unsaved.stored(reservation_id)
        if not late:
            # A late answer has said what there is to say.
            _log_result(reservation_id, "settle", result)
        return result

    async def not_charged(self, reservation_id: int, proof: NoContactProof) -> Closed:
        """The only way for a call that was dispatched to cost nothing."""
        # `type(...) is`: nothing that merely looks like a proof.
        if type(proof) is not NoContactProof:
            raise TypeError("a NoContactProof is required")
        if proof.reservation_id != reservation_id:
            raise ValueError("the proof is for another reservation")
        async with self._sessions() as session, session.begin():
            row = await rows.lock_reservation(session, BUDGET, reservation_id)
            result = _refusal(row, ReservationStatus.DISPATCHED)
            if row is not None and result is None:
                await rows.move_money(session, BUDGET, row, _NOTHING)
                await rows.mark_closed(
                    session,
                    BUDGET,
                    row,
                    ReservationStatus.NOT_CHARGED,
                    _NOTHING,
                    no_charge_reason=proof.reason,
                )
        done = result or Closed.NOT_CHARGED
        _log_result(reservation_id, "not_charged", done)
        return done

    async def charge_in_full(self, reservation_id: int) -> Closed:
        """It was sent and nobody knows what it did cost: any HTTP error, a
        timeout, a lost connection, an answer without its usage."""
        async with self._sessions() as session, session.begin():
            row = await rows.lock_reservation(session, BUDGET, reservation_id)
            result = _refusal(row, ReservationStatus.DISPATCHED)
            if row is not None and result is None:
                await self._charge_in_full(session, row)
        done = result or Closed.SETTLED_UNKNOWN
        _log_result(reservation_id, "charge_in_full", done)
        return done

    async def charge_unusable_usage(self, reservation_id: int) -> Closed:
        """It was answered, but the reported tokens contradict themselves.

        More than was reserved may hide behind that, and nobody can tell. So
        the whole reservation is charged and everything stops, also if the
        answer came too late to change the charge.
        """
        # Before anything is stored: if storing fails, this line is all there is.
        log.error("budget_usage_unusable", reservation_id=reservation_id)
        try:
            async with self._sessions() as session, session.begin():
                row = await rows.lock_reservation(session, BUDGET, reservation_id)
                result = _refusal(row, ReservationStatus.DISPATCHED)
                if row is not None and result is None:
                    await self._charge_in_full(session, row)
                await pull_emergency_stop(
                    session,
                    BUDGET,
                    f"reservation {reservation_id}: the reported usage cannot be true",
                )
        except BaseException:
            self._keep(reservation_id, None)
            raise
        self._unsaved.stored(reservation_id)
        done = result or Closed.SETTLED_UNKNOWN
        _log_result(reservation_id, "charge_unusable_usage", done)
        return done

    async def release(self, reservation_id: int) -> Closed:
        """It was never sent, and never will be."""
        async with self._sessions() as session, session.begin():
            row = await rows.lock_reservation(session, BUDGET, reservation_id)
            result = _refusal(row, ReservationStatus.RESERVED)
            if row is not None and result is None:
                await self._release(session, row)
        done = result or Closed.RELEASED
        _log_result(reservation_id, "release", done)
        return done

    async def clean_up(self) -> CleanUp:
        """Close what nobody closed: a worker crashed, or its database failed.

        One transaction each. One that cannot be closed is passed by, so it
        holds up nobody; the next run tries it again. Those do not count
        toward the limit of a run: enough of them would otherwise use it up,
        every time.
        """
        # First: what is known is better than the worst case.
        await self.store_unsaved()
        released = charged = failed = 0
        after: rows.Position | None = None
        while released + charged < MAX_CLOSED_PER_RUN:
            row: rows.Locked | None = None
            problem: str | None = None
            try:
                async with self._sessions() as session, session.begin():
                    row = await rows.lock_next_overdue(
                        session,
                        BUDGET,
                        dispatched_grace=DISPATCHED_GRACE,
                        after=after,
                    )
                    if row is None:
                        break
                    if row.id in self._unsaved:
                        # Its real cost is known here, and may be higher.
                        after = row.position
                        continue
                    if row.status is ReservationStatus.RESERVED:
                        result = await self._release(session, row)
                    else:
                        result = await self._charge_in_full(session, row)
            except Exception as exc:
                if row is None:
                    # Not this reservation, the database. No use going on.
                    raise
                problem = type(exc).__name__
            after = row.position
            if problem is not None:
                failed += 1
                log.error(
                    "budget_clean_up_failed", reservation_id=row.id, error_type=problem
                )
                continue
            if result is Closed.RELEASED:
                released += 1
            else:
                charged += 1
            # Either way somebody did not finish what they began.
            log.warning(
                "budget_reservation_cleaned_up",
                reservation_id=row.id,
                result=result.value,
                reserved_usd=_plain(row.reserved_usd),
            )
        return CleanUp(released=released, charged_in_full=charged, failed=failed)

    async def store_unsaved(self) -> None:
        """Store the answers this process could not store before.

        Raises nothing: what cannot be stored stays kept. If the database works
        and only this one cannot be stored, the emergency stop is pulled on its
        own, so that the other processes stop too and a restart changes
        nothing.
        """
        for reservation_id, usage in self._unsaved.all():
            problem: str | None = None
            try:
                if usage is None:
                    await self.charge_unusable_usage(reservation_id)
                else:
                    await self.settle(reservation_id, usage)
            except Exception as exc:
                problem = type(exc).__name__
            if problem is None:
                continue
            log.error(
                "budget_answer_still_unsaved",
                reservation_id=reservation_id,
                error_type=problem,
            )
            # The database is down, most likely, and then this fails as well.
            # If it only failed for a moment, everything stops although the
            # next try may work: the safe side.
            with contextlib.suppress(Exception):
                async with self._sessions() as session, session.begin():
                    await pull_emergency_stop(
                        session,
                        BUDGET,
                        f"the answer for reservation {reservation_id} cannot be stored",
                        # Tried every half minute. Every time it is in the log, above.
                        only_if_off=True,
                    )

    def _keep(self, reservation_id: int, usage: TokenUsage | None) -> None:
        self._unsaved.keep(reservation_id, usage)
        # After a crash this line is all there is. So it has the tokens.
        log.error(
            "budget_answer_kept",
            reservation_id=reservation_id,
            used_input_tokens=usage and usage.input_tokens,
            used_cached_input_tokens=usage and usage.cached_input_tokens,
            used_cache_write_tokens=usage and usage.cache_write_tokens,
            used_output_tokens=usage and usage.output_tokens,
        )

    async def _answer_without_record(
        self, session: AsyncSession, reservation_id: int
    ) -> Closed:
        """Reservations are never deleted. So a call was made that nobody
        reserved money for, and nothing here can be trusted any more."""
        log.error("budget_answer_without_reservation", reservation_id=reservation_id)
        await pull_emergency_stop(
            session, BUDGET, f"an answer for the unknown reservation {reservation_id}"
        )
        return Closed.NOT_POSSIBLE

    # Each of the following needs the lock on the reservation.

    async def _charge(
        self, session: AsyncSession, row: rows.Locked, usage: TokenUsage
    ) -> Closed:
        cost = await self._cost(session, row, usage)
        if cost.above_reservation:
            # Before it is stored: if storing fails, this line is all there is.
            # The emergency stop is pulled by the database at COMMIT.
            log.error("budget_reservation_exceeded", **_comparison(row, usage, cost))
        await rows.move_money(session, BUDGET, row, cost.usd)
        await rows.mark_closed(
            session, BUDGET, row, ReservationStatus.SETTLED, cost.usd, usage=usage
        )
        if cost.above_reservation:
            return Closed.SETTLED_ABOVE_RESERVATION
        return Closed.SETTLED

    async def _charge_in_full(self, session: AsyncSession, row: rows.Locked) -> Closed:
        await rows.move_money(session, BUDGET, row, row.reserved_usd)
        await rows.mark_closed(
            session, BUDGET, row, ReservationStatus.SETTLED_UNKNOWN, row.reserved_usd
        )
        return Closed.SETTLED_UNKNOWN

    async def _release(self, session: AsyncSession, row: rows.Locked) -> Closed:
        await rows.move_money(session, BUDGET, row, _NOTHING)
        await rows.mark_closed(
            session, BUDGET, row, ReservationStatus.RELEASED, _NOTHING
        )
        return Closed.RELEASED

    async def _cost(
        self, session: AsyncSession, row: rows.Locked, usage: TokenUsage
    ) -> _Cost:
        price = await rows.price_of(session, BUDGET, row)
        usd = actual_usd(price.rates, usage)
        beyond = usage.input_tokens > price.max_input_tokens
        if beyond:
            usd = max(usd, row.reserved_usd)
        return _Cost(
            usd,
            beyond_the_price=beyond,
            above_reservation=beyond
            or usd > row.reserved_usd
            or usage.input_tokens > row.input_tokens
            or usage.output_tokens > row.max_output_tokens,
        )

    async def _late_answer(
        self, session: AsyncSession, row: rows.Locked, usage: TokenUsage
    ) -> Closed:
        """An answer for a reservation that is not under way. No amount
        changes any more; the question is whether one would have to."""
        result = Closed.NOT_POSSIBLE if row.status in _OPEN else Closed.ALREADY_CLOSED
        if usage == row.usage:
            # The same answer, reported twice.
            return result
        cost = await self._cost(session, row, usage)
        on_record = row.charged_usd or _NOTHING
        facts = {
            **_comparison(row, usage, cost),
            "status": row.status.value,
            # What stays on record, and what it should have been.
            "charged_usd": _plain(on_record),
            "cost_usd": _plain(cost.usd),
        }
        # Nothing is on record for a reservation that was released or is still
        # only reserved (then the call was made without being dispatched), or
        # not charged (then there was contact after all). Every cost is above
        # that.
        if cost.above_reservation or cost.usd > on_record:
            # Before the stop, for the case that pulling it fails.
            log.error("budget_late_answer_not_covered", **facts)
            await pull_emergency_stop(
                session,
                BUDGET,
                f"reservation {row.id}: an answer came that its charge does not cover",
            )
        else:
            log.warning("budget_late_answer", **facts)
        return result


def _refusal(row: rows.Locked | None, needed: ReservationStatus) -> Closed | None:
    """Why it cannot be closed this way. None: it can."""
    if row is None:
        return Closed.NOT_POSSIBLE
    if row.status is needed:
        return None
    return Closed.NOT_POSSIBLE if row.status in _OPEN else Closed.ALREADY_CLOSED


def _log_result(reservation_id: int, action: str, result: Closed) -> None:
    # After the commit: before it, nothing has happened yet.
    if result is Closed.NOT_POSSIBLE:
        # A mistake of the caller.
        log.warning(
            "budget_close_not_possible", reservation_id=reservation_id, action=action
        )
    else:
        log.info(
            "budget_reservation_closed",
            reservation_id=reservation_id,
            action=action,
            result=result.value,
        )


def _comparison(row: rows.Locked, usage: TokenUsage, cost: _Cost) -> dict[str, object]:
    """What was set aside and what was used, for the log."""
    return {
        "reservation_id": row.id,
        "input_tokens": row.input_tokens,
        "used_input_tokens": usage.input_tokens,
        "max_output_tokens": row.max_output_tokens,
        "used_output_tokens": usage.output_tokens,
        "reserved_usd": _plain(row.reserved_usd),
        "charged_usd": _plain(cost.usd),
        "beyond_the_price": cost.beyond_the_price,
    }


def _plain(amount: Decimal) -> str:
    # str() would write a small amount as 1E-8.
    return format(amount, "f")
