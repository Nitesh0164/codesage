"""The repositories a signed-in user may see.

Acts for users only, and never with the all-seeing context system code
has: everything it reads is limited by the user's own access.

Each method is one transaction: the access check and the read happen
together, and the lock the check takes is released when both are done.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.permissions import Permission
from app.core.clock import Clock, utc_now
from app.core.errors import NotFoundError
from app.repositories import tenant
from app.repositories.context import UserContext
from app.repositories.tenant import VisibleRepository
from app.services.paging import MAX_PAGE_SIZE, rows_to_fetch, split_page
from app.services.repo_authz import RepoAuthorizer
from app.services.sessions import SignedInUser

DEFAULT_PAGE_SIZE = 50

__all__ = [
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "RepositoryPage",
    "RepositoryService",
    "VisibleRepository",
]


@dataclass(frozen=True)
class RepositoryPage:
    repositories: list[VisibleRepository]
    # Pass as ``after`` to get the next page; ``None`` = this was the last.
    next_after: int | None
    # Start of the user's last complete access sync (``None`` = none yet).
    access_synced_at: datetime | None
    # False = the list is empty because the sync is missing or too old,
    # not because the user has no repositories.
    access_is_fresh: bool


class RepositoryService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        max_age: timedelta,
        text_version: str | None = None,
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        self._max_age = max_age
        # The consent text that is current. Without it (None) no consent
        # counts, and every repository shows its reviews as off.
        self._text_version = text_version
        self._clock = clock
        self._authorizer = RepoAuthorizer(max_age=max_age, clock=clock)

    async def list_for(
        self, user: SignedInUser, *, limit: int, after_id: int | None = None
    ) -> RepositoryPage:
        """One page of what this user may see right now."""
        ctx = UserContext(user.user_id)
        fresh_after = self._clock() - self._max_age
        async with self._sessions() as session, session.begin():
            found = await tenant.list_repositories(
                session,
                ctx,
                fresh_after=fresh_after,
                limit=rows_to_fetch(limit),
                after_id=after_id,
                current_version=self._text_version,
            )
            synced_at = await tenant.access_synced_at(session, ctx)
        page, has_more = split_page(found, limit)
        return RepositoryPage(
            repositories=page,
            next_after=page[-1].repository_id if has_more else None,
            access_synced_at=synced_at,
            access_is_fresh=synced_at is not None and synced_at > fresh_after,
        )

    async def get_for(
        self, user: SignedInUser, repository_id: int
    ) -> VisibleRepository:
        """One repository, if this user may read it. Otherwise 404."""
        async with self._sessions() as session, session.begin():
            grant = await self._authorizer.require_repo_access(
                session, user, repository_id, Permission.READ
            )
            found = await tenant.get_repository(
                session, grant, current_version=self._text_version
            )
        if found is None:
            raise NotFoundError()
        return found
