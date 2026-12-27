"""Ending a user's GitHub access: one step, used from three places.

    the user revoked the App at GitHub  (webhook `github_app_authorization`)
    GitHub rejected the stored token    (HTTP 401 during a sync)
    GitHub refused the refresh token    (it is wrong, used or expired)

In all three CodeSage can no longer ask GitHub what this user may see, so
it must stop assuming anything. ``end_github_access`` does four things in
the CALLER's transaction, all or none:

    1. delete the stored GitHub tokens
    2. delete every repo_access row of the user
    3. end the user's login sessions, in every browser
    4. clear the user's sync times

The user's row itself stays. Signing in again starts from a clean state.

The caller must hold the lock on the user's row (``users.lock_user``); that
is what keeps a sync that is still running from writing rows back.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories import repo_access, sessions, user_credentials, users
from app.repositories.context import SystemContext


@dataclass(frozen=True)
class EndedAccess:
    """Counts for the log. No name, no token."""

    had_stored_grant: bool
    repositories_removed: int
    logins_ended: int

    @property
    def changed_anything(self) -> bool:
        return bool(
            self.had_stored_grant or self.repositories_removed or self.logins_ended
        )


async def end_github_access(
    session: AsyncSession,
    ctx: SystemContext,
    user_id: int,
    now: datetime,
    *,
    logins_until: datetime | None = None,
) -> EndedAccess:
    """See the module docstring. ``logins_until``: leave sessions created
    after this time alone (they belong to a later sign-in)."""
    had = await user_credentials.delete_credential(session, ctx, user_id)
    removed = await repo_access.delete_user_access(session, ctx, user_id)
    ended = await sessions.revoke_user_sessions(
        session, ctx, user_id, now, created_until=logins_until
    )
    await users.clear_access_sync(session, ctx, user_id)
    return EndedAccess(
        had_stored_grant=had, repositories_removed=removed, logins_ended=ended
    )
