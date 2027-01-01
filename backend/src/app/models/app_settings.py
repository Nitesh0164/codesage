"""The switches an administrator can use while CodeSage runs. One row.

``ai_enabled``, ``sandbox_enabled`` and ``signups_enabled`` are the everyday
switches. ``ai_emergency_stop`` is the red button: it beats ``ai_enabled``, it
says since when and why, and the database itself refuses every new
reservation and every dispatch from its COMMIT on (migration ``0011``). A
request dispatched before that may still be on its way, and can be settled.

    UPDATE app_settings SET ai_emergency_stop = true

is enough: the database fills in the time and a reason that is missing.

If a call cost more than was reserved or charged, or its usage cannot be true, that is a
NEW stop even if one is on: new time, and this as the reason (migration ``0017``,
``pull_emergency_stop``). So nobody lifts it who has only seen the earlier one. A person
who presses the button, and an answer that cannot be stored yet, change nothing of a
stop that is on.

``signups_enabled`` is about people who have never signed in. Everybody else, and the
administrators, get in whatever it says (``app.services.accounts``).

The row cannot be deleted. If it is missing all the same, every switch counts
as off and nothing can be reserved.
"""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, SmallInteger, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

THE_ROW = 1
MAX_STOP_REASON_LENGTH = 200


class AppSettings(Base):
    __tablename__ = "app_settings"
    __table_args__ = (
        CheckConstraint(f"id = {THE_ROW}", name="one_row"),
        CheckConstraint(
            "ai_emergency_stop = (ai_emergency_stopped_at IS NOT NULL)"
            " AND ai_emergency_stop = (ai_emergency_stop_reason IS NOT NULL)",
            name="stop_has_time_and_reason",
        ),
    )

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    ai_enabled: Mapped[bool] = mapped_column(server_default=text("false"))
    sandbox_enabled: Mapped[bool] = mapped_column(server_default=text("false"))
    signups_enabled: Mapped[bool] = mapped_column(server_default=text("true"))

    ai_emergency_stop: Mapped[bool] = mapped_column(server_default=text("false"))
    ai_emergency_stopped_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    ai_emergency_stop_reason: Mapped[str | None] = mapped_column(
        String(MAX_STOP_REASON_LENGTH)
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), onupdate=text("now()")
    )
