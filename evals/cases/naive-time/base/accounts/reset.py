"""Links to set a new password."""

from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True)
class ResetLink:
    user_id: int
    created_at: datetime


def new_link(user_id: int) -> ResetLink:
    return ResetLink(user_id, datetime.now(UTC))
