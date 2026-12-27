"""Which signed-in user may see which repository, and with which permission.

GitHub decides this; CodeSage only keeps a copy. The copy is made by the
access sync (``app.services.access_sync``), which asks GitHub with the
user's own token and then replaces all of the user's rows at once.

A row alone grants nothing. It counts only while ALL of these hold
(``app.repositories.repo_access.effective_access`` checks them together):

    the user's last complete sync is recent  (users.access_synced_at)
    the repository is not removed            (repositories.removed_at)
    the repository still belongs to the installation the row was listed
    under                                    (installation_id, see below)
    that installation is neither suspended nor uninstalled

``installation_id`` is the installation through which GitHub listed the
repository for this user. If the repository later moves to another
installation (a transfer to a different owner), the row no longer matches
and stops counting, without anybody having to delete it.

Deleting a user, a repository or an installation deletes the rows
(CASCADE): access never outlives what it refers to.
"""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

# GitHub's five repository roles, weakest first. The order is used to
# compare ("at least write"); the names are what the column may hold.
PERMISSION_LEVELS: tuple[str, ...] = ("read", "triage", "write", "maintain", "admin")


class RepoAccess(Base):
    __tablename__ = "repo_access"
    __table_args__ = (
        CheckConstraint(
            "permission IN ('read', 'triage', 'write', 'maintain', 'admin')",
            name="permission_known",
        ),
    )

    # Together the primary key: at most one row per user and repository.
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    # Indexed: "nobody may see this repository any more" deletes by it.
    repository_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("repositories.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    installation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("installations.id", ondelete="CASCADE"), index=True
    )
    permission: Mapped[str] = mapped_column(String(16))
    # The start time of the sync that wrote the row. Every row of one user
    # carries the same value after a sync.
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
