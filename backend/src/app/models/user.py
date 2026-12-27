"""One row per person who has signed in with GitHub.

The identity is ``github_user_id``, GitHub's number for the account. It
never changes. The login name can be changed by its owner, and a freed name
can be taken by somebody else, so it is stored as a label only.

No email address is stored: CodeSage does not ask GitHub for it.
"""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Identity, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("github_user_id > 0", name="github_user_id_positive"),
    )

    # Our own id. Other tables point at this, not at GitHub's number.
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    github_user_id: Mapped[int] = mapped_column(BigInteger, unique=True)

    # As GitHub last told us, refreshed at every sign-in. Labels.
    github_login: Mapped[str] = mapped_column(String(255))
    name: Mapped[str | None] = mapped_column(String(255))
    avatar_url: Mapped[str | None] = mapped_column(String(500))

    last_login_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    # --- Access sync (see app.services.access_sync) ---------------------------
    # Start time of the last COMPLETE sync. The user's rows in repo_access
    # count only while this is recent; NULL = never synced = no access.
    access_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # "Something changed, sync soon": set at sign-in and by installation
    # events. A sync that started before this time does not satisfy it.
    access_sync_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    # After a failed attempt (GitHub down, rate limit): not again before
    # this time. Cleared by a complete sync.
    access_sync_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), onupdate=text("now()")
    )
