"""``require_repo_access``: may this user use this repository?

The ONE way for a request of a signed-in user to get at a repository.
Whatever is wrong, the answer is the same ``NotFoundError`` (404):

    no such repository
    somebody else's repository
    the user's access is too old to trust
    the repository was removed, its installation suspended or uninstalled
    the user's permission is lower than needed

A caller cannot tell these apart, so the API cannot be used to find out
which repositories exist. The reason goes to the log, with ids only.

The check runs inside the caller's transaction and returns a ``RepoGrant``
that is valid in that transaction only (see ``app.repositories.context``).
Check and use therefore share one transaction, and the lock taken by the
check holds until both are done.
"""

from datetime import timedelta

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.permissions import Permission
from app.core.clock import Clock, utc_now
from app.core.errors import NotFoundError
from app.repositories import tenant
from app.repositories.context import RepoGrant, UserContext
from app.services.sessions import SignedInUser

log = structlog.get_logger(__name__)


class RepoAuthorizer:
    def __init__(self, *, max_age: timedelta, clock: Clock = utc_now) -> None:
        # How old a user's last complete access sync may be
        # (ACCESS_MAX_AGE_MINUTES). Older = no access to anything.
        self._max_age = max_age
        self._clock = clock

    async def require_repo_access(
        self,
        session: AsyncSession,
        user: SignedInUser,
        repo_id: int,
        min_permission: Permission,
    ) -> RepoGrant:
        """A grant for this repository, or ``NotFoundError``.

        ``session`` must have its transaction open: the grant is tied to
        it. Never keep a grant; ask again in the next transaction.
        """
        decision = await tenant.authorize_repository(
            session,
            UserContext(user.user_id),
            repo_id,
            needed=min_permission,
            fresh_after=self._clock() - self._max_age,
        )
        if isinstance(decision, RepoGrant):
            return decision
        log.info(
            "repo_access_denied",
            user_id=user.user_id,
            repository_id=repo_id,
            needed=min_permission.value,
            reason=decision.value,
        )
        raise NotFoundError()
