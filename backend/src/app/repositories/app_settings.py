"""``app_settings``: the switches as they are right now, and pulling the stop.

Whether somebody new may sign in is asked on its own (``new_users_allowed``), because
that answer has to hold until the user is stored.

``pull_emergency_stop`` is the only change code can make: towards the safe
side. Lifting a stop and every other switch is for a person
(``app.repositories.admin_changes``).
"""

from dataclasses import dataclass

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AppSettings
from app.models.app_settings import MAX_STOP_REASON_LENGTH, THE_ROW
from app.repositories.context import SystemContext


@dataclass(frozen=True)
class Switches:
    """A copy, true for the moment it was read. Never keep one."""

    ai_enabled: bool
    sandbox_enabled: bool
    signups_enabled: bool
    ai_emergency_stop: bool

    @property
    def ai_allowed(self) -> bool:
        """The emergency stop beats the everyday switch."""
        return self.ai_enabled and not self.ai_emergency_stop


# Nobody knows what was switched off, so everything is.
_ROW_IS_MISSING = Switches(
    ai_enabled=False,
    sandbox_enabled=False,
    signups_enabled=False,
    ai_emergency_stop=True,
)


async def read_switches(session: AsyncSession, ctx: SystemContext) -> Switches:
    _require(ctx)
    # Columns, not the object: an object the session loaded earlier would
    # keep its old values, and a stop would go unnoticed.
    found = await session.execute(
        select(
            AppSettings.ai_enabled,
            AppSettings.sandbox_enabled,
            AppSettings.signups_enabled,
            AppSettings.ai_emergency_stop,
        ).where(AppSettings.id == THE_ROW)
    )
    row = found.one_or_none()
    if row is None:
        return _ROW_IS_MISSING
    return Switches(
        ai_enabled=row.ai_enabled,
        sandbox_enabled=row.sandbox_enabled,
        signups_enabled=row.signups_enabled,
        ai_emergency_stop=row.ai_emergency_stop,
    )


async def new_users_allowed(session: AsyncSession, ctx: SystemContext) -> bool:
    """Asked in the transaction that creates a user, and true until its end.

    ``FOR SHARE``: whoever switches it off waits until this user is committed, and who
    comes later waits for the switch. So once "off" is answered, nobody gets in any
    more. Without the row nobody does.
    """
    _require(ctx)
    found = await session.scalar(
        select(AppSettings.signups_enabled)
        .where(AppSettings.id == THE_ROW)
        .with_for_update(read=True)
    )
    return found is True


async def pull_emergency_stop(
    session: AsyncSession, ctx: SystemContext, reason: str, *, only_if_off: bool = False
) -> bool:
    """From the commit on nothing is reserved or dispatched any more.

    Also if a stop is on already, this is a NEW one, with its own time and reason:
    whoever lifts the one that was shown has not seen this (the same rule as for an
    overrun, migration ``0017``).

    ``only_if_off``: for something that is tried again and again. It would give the stop
    a new time every half minute, and hide a reason that is worth more. Then a stop that
    is on stays as it is, and the answer is False.
    """
    _require(ctx)
    # Locked first. Somebody may be lifting an earlier stop right now: an
    # UPDATE that only wants rows without a stop would skip this one instead of
    # waiting, and the new stop would be lost.
    is_on = await session.scalar(
        select(AppSettings.ai_emergency_stop)
        .where(AppSettings.id == THE_ROW)
        .with_for_update()
    )
    if is_on is None or (is_on and only_if_off):
        return False
    await session.execute(
        update(AppSettings)
        .where(AppSettings.id == THE_ROW)
        # Cut to the length of the column: a stop must not fail over its text.
        .values(
            ai_emergency_stop=True,
            # Later than the other one, also if the clock was put back.
            ai_emergency_stopped_at=func.greatest(
                func.clock_timestamp(),
                AppSettings.ai_emergency_stopped_at + text("interval '1 microsecond'"),
            ),
            ai_emergency_stop_reason=reason[:MAX_STOP_REASON_LENGTH],
        )
    )
    return True


def _require(ctx: object) -> None:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
