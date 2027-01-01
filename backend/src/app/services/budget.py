"""What reserving and settling have in common: words, times and results.

The life of one call:

    reserve    ``BudgetGate.reserve``     money set aside, nothing sent
    dispatch   ``BudgetGate.dispatch``    committed; only now may it be sent, ONCE
    close      ``BudgetSettler``          the cost, or the proof that there is none

Whoever makes the call never repeats it: a second attempt needs a second
reservation. Whatever nobody closes is closed by the clean-up.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from app.core.money import TokenUsage
from app.repositories.context import SystemContext

BUDGET = SystemContext("budget")

# From reserving to sending. The database refuses to dispatch after it.
RESERVATION_TTL = timedelta(minutes=10)
# How long after that a call that was sent may still be under way. The limit
# for one call (4.3) has to be shorter.
DISPATCHED_GRACE = timedelta(minutes=5)


class Refusal(StrEnum):
    """Why no money was set aside. No call may be made."""

    EMERGENCY_STOP = "emergency_stop"
    # This process could not store what a call did cost (``UnsavedAnswers``).
    UNSAVED_ANSWER = "unsaved_answer"
    # The repository is unknown or not with an active installation.
    NO_ACCOUNT = "no_account"
    # The run is not one of this repository and its present owner.
    WRONG_RUN = "wrong_run"
    NO_PRICE = "no_price"
    # More input than the price is for.
    PRICE_DOES_NOT_COVER = "price_does_not_cover"
    GLOBAL_MONTH = "global_month_exhausted"
    GLOBAL_DAY = "global_day_exhausted"
    ACCOUNT_MONTH = "account_month_exhausted"
    # A new price came in between. Asking again is harmless.
    TRY_AGAIN = "try_again"


@dataclass(frozen=True)
class Reserved:
    reservation_id: int
    amount_usd: Decimal
    expires_at: datetime


class Dispatch(StrEnum):
    # Committed by THIS call. The only answer after which anything may be sent.
    # An exception instead of an answer (a COMMIT that got lost) means: do not.
    GO = "go"
    # Dispatched or closed before, by whomever. Sending would be a second call.
    NOT_RESERVED = "not_reserved"
    EXPIRED = "expired"
    EMERGENCY_STOP = "emergency_stop"
    UNSAVED_ANSWER = "unsaved_answer"


class Closed(StrEnum):
    RELEASED = "released"
    NOT_CHARGED = "not_charged"
    SETTLED = "settled"
    # Settled with the real cost, but more was used than reserved, in money or
    # in tokens. The emergency stop is on.
    SETTLED_ABOVE_RESERVATION = "settled_above_reservation"
    SETTLED_UNKNOWN = "settled_unknown"
    # Somebody was faster. Nothing was changed.
    ALREADY_CLOSED = "already_closed"
    # It is in a state for which this is not possible. Nothing was changed.
    NOT_POSSIBLE = "not_possible"


class UnsavedAnswers:
    """Answers whose cost could not be stored, kept in memory. One per process,
    shared by its gate and its settler.

    The database failed, or the job was cancelled, just when a call was being
    settled. Without this only the clean-up would remain, and it knows
    nothing of the answer: a call that did cost more than was reserved would be
    recorded too low, and nothing would stop. So as long as one is in here, the
    process sends nothing, and it keeps trying to store it: every half minute,
    before every clean-up, and once more when the worker stops.

    What it cannot survive is a crash of the process in the same moment. Then
    the error in the log, with the tokens, is all there is.
    """

    def __init__(self) -> None:
        # None: the reported usage cannot be true.
        self._answers: dict[int, TokenUsage | None] = {}

    def __bool__(self) -> bool:
        return bool(self._answers)

    def __contains__(self, reservation_id: object) -> bool:
        return reservation_id in self._answers

    def keep(self, reservation_id: int, usage: TokenUsage | None) -> None:
        self._answers[reservation_id] = usage

    def stored(self, reservation_id: int) -> None:
        self._answers.pop(reservation_id, None)

    def all(self) -> list[tuple[int, TokenUsage | None]]:
        return list(self._answers.items())


@dataclass(frozen=True)
class CleanUp:
    released: int
    charged_in_full: int
    # Could not be closed. They stay, and an error was logged for each.
    failed: int
