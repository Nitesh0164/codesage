"""Putting a consent text into force: a deliberate act, and a final one.

A new text takes three steps, in any order of the first two:

    1. the text is in the code (``app.core.consent_text``)
    2. every process is started with ``CONSENT_TEXT_VERSION`` naming it
    3. a person activates it: ``uv run poe consent-text-activate vN``

Until 2 and 3 agree, no consent counts anywhere: reviews are off, and
nobody can give consent. That is the safe side, and it is why step 3 is not
done by whichever process happens to start first: a wrong setting would
then retire the current text for good.
"""

from dataclasses import dataclass
from enum import StrEnum

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock, utc_now
from app.core.consent_text import text_for, version_number
from app.repositories.consent_activations import (
    activate,
    lock_for_activation,
    newest_activated_number,
)
from app.repositories.consents import end_consents_for_older_texts
from app.repositories.context import SystemContext

log = structlog.get_logger(__name__)

OPERATOR = SystemContext("consent_text_activation")


class Activation(StrEnum):
    ACTIVATED = "activated"
    # It is the one in force. Nothing was written.
    ALREADY_IN_FORCE = "already_in_force"
    # A newer text was activated. This one never comes back.
    TOO_OLD = "too_old"
    # The settings name another version. Nothing was written.
    NOT_CONFIGURED = "not_configured"


@dataclass(frozen=True)
class TextStatus:
    configured: str
    in_force: str | None

    @property
    def agree(self) -> bool:
        return self.configured == self.in_force


class ConsentTextActivator:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        configured_version: str,
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        self._clock = clock
        # Raises for a version without a text: it can never be activated.
        self._configured = text_for(configured_version).version

    async def status(self) -> TextStatus:
        async with self._sessions() as session:
            number = await newest_activated_number(session, OPERATOR)
        return TextStatus(
            configured=self._configured,
            in_force=None if number is None else f"v{number}",
        )

    async def activate(self, version: str) -> Activation:
        """Put ``version`` into force. It has to be named by the settings
        too, so a slip of the hand cannot retire the current text.

        The same transaction ends the consents for every older text. They
        do not count anyway, but a process of an older release, which looks
        only at its own setting, would not know that.
        """
        number = version_number(version)
        if number is None or version != self._configured:
            return Activation.NOT_CONFIGURED
        async with self._sessions() as session, session.begin():
            await lock_for_activation(session, OPERATOR)
            newest = await newest_activated_number(session, OPERATOR)
            if newest is not None and number < newest:
                return Activation.TOO_OLD
            written = await activate(session, OPERATOR, number)
            ended = await end_consents_for_older_texts(
                session, OPERATOR, version, now=self._clock()
            )
        if not written:
            return Activation.ALREADY_IN_FORCE
        log.info("consent_text_activated", text_version=version, consents_ended=ended)
        return Activation.ACTIVATED
