"""What administrators did, and when. Written once, never changed.

Every request to an ``/admin`` route adds a row BEFORE the route's code
runs. Two more kinds of rows are about one repository (``target_type``
"repository") and are written in the same transaction as what they record:
consent withdrawn by its administrator while GitHub could not be asked whether
they still are one, and a review somebody asked for again. And one is CodeSage's own:
a repository became public, which ended its sandbox approval. Its actor is 0, nobody.
A row holds ids and fixed names only:

    who     actor_user_id (ours) and actor_github_user_id (GitHub's)
    what    action (a fixed name such as ``admin.audit_log.read``),
            the HTTP method and the route TEMPLATE
    on what target_type + target_id, for actions on one object
    which   request_id, the same id the logs of that request carry
    values  old_value and new_value, for a change that was made: in the same
            transaction, so the row exists exactly if the change does

Never a name, a token, a query string or a request body. The values have a few
fixed forms (``VALUE_PATTERN``), and the database takes nothing else.

No foreign keys, on purpose: a record must survive the deletion of the
user or the object it points to. That is also why the GitHub id is stored
next to our own id.

The table is append-only. The application has no function that changes or
deletes a row, and the database refuses both with a trigger (see migration
``0005``).
"""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Identity, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

# What ``action`` may look like: lower-case words joined by dots.
ACTION_PATTERN = r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$"

# On or off, an amount of money, or reviews "per day/per month".
VALUE_PATTERN = r"^(on|off|[0-9]{1,7}\.[0-9]{8}|[0-9]{1,5}/[0-9]{1,5})$"


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (
        CheckConstraint(f"action ~ '{ACTION_PATTERN}'", name="action_is_a_fixed_name"),
        CheckConstraint(
            "(target_type IS NULL) = (target_id IS NULL)", name="target_is_complete"
        ),
        CheckConstraint(
            "(old_value IS NULL) = (new_value IS NULL)", name="values_are_complete"
        ),
        CheckConstraint(
            f"old_value ~ '{VALUE_PATTERN}' AND new_value ~ '{VALUE_PATTERN}'",
            name="values_have_a_fixed_form",
        ),
        Index("ix_audit_log_actor_user_id", "actor_user_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    actor_user_id: Mapped[int] = mapped_column(BigInteger)
    actor_github_user_id: Mapped[int] = mapped_column(BigInteger)

    action: Mapped[str] = mapped_column(String(64))
    method: Mapped[str] = mapped_column(String(8))
    route: Mapped[str] = mapped_column(String(200))

    target_type: Mapped[str | None] = mapped_column(String(32))
    target_id: Mapped[int | None] = mapped_column(BigInteger)

    old_value: Mapped[str | None] = mapped_column(String(64))
    new_value: Mapped[str | None] = mapped_column(String(64))

    request_id: Mapped[str] = mapped_column(String(64))
