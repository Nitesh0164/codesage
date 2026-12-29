"""Queries for ``consent_text_activations``: which consent text is in force.

``is_in_force`` is the condition every question about consent carries (see
``app.repositories.consents.active_consents``). It is part of the same
statement as the rest of the question, so there is no moment between
"which text counts?" and "is there a consent for it?".

Nothing here commits.
"""

from sqlalchemy import ColumnElement, false, func, literal, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.consent_text import version_number
from app.models import ConsentTextActivation
from app.repositories.context import SystemContext

# Whoever gives consent holds this until the commit. It waits for an activation
# that is under way, and an activation waits for it.
HOLD_THE_TEXT = text("LOCK TABLE consent_text_activations IN ROW SHARE MODE")
# One activation at a time, and nobody gives consent meanwhile. Reading, and
# so every gate, goes on.
_ACTIVATE_ALONE = text("LOCK TABLE consent_text_activations IN EXCLUSIVE MODE")


def is_in_force(version: str) -> ColumnElement[bool]:
    """``version`` is the newest text that was activated.

    Not "was activated once": an older one never counts again. No row at
    all, or something that is no version: the answer is no.
    """
    number = version_number(version)
    if number is None:
        return false()
    newest = select(func.max(ConsentTextActivation.version_number)).scalar_subquery()
    return literal(number) == newest


async def newest_activated_number(
    session: AsyncSession, ctx: SystemContext
) -> int | None:
    _require(ctx)
    found = await session.execute(
        select(func.max(ConsentTextActivation.version_number))
    )
    return found.scalar_one()


async def lock_for_activation(session: AsyncSession, ctx: SystemContext) -> None:
    _require(ctx)
    await session.execute(_ACTIVATE_ALONE)


async def activate(session: AsyncSession, ctx: SystemContext, number: int) -> bool:
    """Put a text into force. False if exactly this one was activated before.

    The database refuses a number below the newest one (a trigger).
    """
    _require(ctx)
    inserted = await session.execute(
        insert(ConsentTextActivation)
        .values(version_number=number)
        .on_conflict_do_nothing(index_elements=[ConsentTextActivation.version_number])
        .returning(ConsentTextActivation.version_number)
    )
    return inserted.scalar_one_or_none() is not None


def _require(ctx: object) -> None:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
