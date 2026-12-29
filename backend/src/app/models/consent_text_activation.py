"""Which consent text is in force: the newest row, and nothing else.

``CONSENT_TEXT_VERSION`` says which text a PROCESS shows. This table says
which text COUNTS, for all processes together. A row is written by a person
(``uv run poe consent-text-activate``), once per version.

It only moves forward. A trigger (migration ``0010``) refuses a version
older than one that is already here, and refuses to change or delete a row.
So a text that was replaced can never come back into force, and with it none
of the consents that were given for it. Going back to an older wording means
publishing it again under a new number.

A process whose configured version is not the newest one here finds no
consent for any repository: too old (not updated yet, or rolled back) and
too new (configured, not yet activated) are both a no.
"""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Integer, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ConsentTextActivation(Base):
    __tablename__ = "consent_text_activations"
    __table_args__ = (
        CheckConstraint(
            "version_number BETWEEN 1 AND 9999", name="version_number_range"
        ),
    )

    # 2 for the text "v2".
    version_number: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False
    )
    activated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
