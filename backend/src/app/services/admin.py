"""Administrators: who is one, and what they may read.

An administrator is a signed-in user whose GitHub user id is listed in
``ADMIN_GITHUB_IDS``. Nothing else makes one: no column in the database,
no route, no header. Removing the id from the setting (and restarting)
takes the rights away, because the check is made on every request.

``authorize`` is called once per admin request, by the one dependency all
``/admin`` routes share. It does three things, in this order:

1. the check. Anybody else gets ``NotFoundError``, the same answer as for
   an address that does not exist;
2. the record. One ``audit_log`` row, committed in its own transaction
   BEFORE the route's code runs. A record that only exists if the request
   succeeds would miss exactly the requests worth looking at;
3. no record, no action. If the row cannot be written, the request ends
   with 503 and the route's code never runs.

What an administrator can read here: the audit log and the list of all
repositories. Never tokens, sessions or keys: the queries behind this
service do not touch those tables.
"""

import re
from dataclasses import dataclass

import structlog
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock, utc_now
from app.core.errors import NotFoundError, ServiceUnavailableError
from app.models.audit_log import ACTION_PATTERN
from app.repositories import admin as admin_queries
from app.repositories import audit_log
from app.repositories.admin import AdminRepository
from app.repositories.audit_log import AuditEntry
from app.repositories.context import AdminContext, issue_admin_context
from app.services.paging import rows_to_fetch, split_page
from app.services.sessions import SignedInUser

log = structlog.get_logger(__name__)

__all__ = [
    "AdminContext",
    "AdminRepository",
    "AdminRepositoryPage",
    "AdminService",
    "AuditEntry",
    "AuditPage",
]

DEFAULT_PAGE_SIZE = 50

_ACTION = re.compile(ACTION_PATTERN)
# Every method the /admin router answers (see its last route). A method
# missing here would make an administrator's request fail with 503 where
# everybody else gets 404: the two lists have to match, and a test
# compares them.
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
_MAX_ROUTE_LENGTH = 200


@dataclass(frozen=True)
class AuditPage:
    entries: list[AuditEntry]
    # Pass as ``before`` to get older entries; ``None`` = these were the last.
    next_before: int | None


@dataclass(frozen=True)
class AdminRepositoryPage:
    repositories: list[AdminRepository]
    next_after: int | None


class AdminService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        admin_github_ids: frozenset[int],
        text_version: str | None = None,
        clock: Clock = utc_now,
    ) -> None:
        self._sessions = session_factory
        # The consent text that is current (see RepositoryService).
        self._text_version = text_version
        # From the settings, read once at startup. Never from a request.
        self._admin_github_ids = frozenset(admin_github_ids)
        self._clock = clock

    def _context_for(self, user: SignedInUser) -> AdminContext | None:
        # `github_user_id`, not `user_id`: our own ids are a different
        # number space, and id 5 here is not GitHub's account 5.
        return issue_admin_context(
            user_id=user.user_id,
            github_user_id=user.github_user_id,
            admin_github_ids=self._admin_github_ids,
        )

    def is_admin(self, user: SignedInUser) -> bool:
        """Only for showing or hiding the admin menu. Grants nothing."""
        return self._context_for(user) is not None

    async def authorize(
        self,
        user: SignedInUser | None,
        *,
        action: str,
        method: str,
        route: str,
        request_id: str,
    ) -> AdminContext:
        """Check, record, and only then let the request continue."""
        admin = None if user is None else self._context_for(user)
        if admin is None:
            log.warning(
                "admin_access_denied",
                user_id=None if user is None else user.user_id,
                action=action,
            )
            raise NotFoundError()
        if (
            _ACTION.fullmatch(action) is None
            or not action.startswith("admin.")
            or method not in _METHODS
            or not 0 < len(route) <= _MAX_ROUTE_LENGTH
        ):
            # A mistake in our own route table, not something a caller can
            # cause. Nothing is recorded, so nothing may happen.
            log.error("audit_entry_invalid", user_id=admin.user_id)
            raise ServiceUnavailableError("The action could not be recorded.")
        problem: str | None = None
        audit_id = 0
        try:
            async with self._sessions() as session, session.begin():
                audit_id = await audit_log.add_entry(
                    session,
                    admin,
                    action=action,
                    method=method,
                    route=route,
                    request_id=request_id,
                    now=self._clock(),
                )
        except (SQLAlchemyError, OSError) as exc:
            # Only the type: a driver's message may quote connection details.
            problem = type(exc).__name__
        if problem is not None:
            log.error(
                "audit_write_failed",
                user_id=admin.user_id,
                action=action,
                error_type=problem,
            )
            raise ServiceUnavailableError("The action could not be recorded.")
        log.info(
            "admin_request", user_id=admin.user_id, action=action, audit_id=audit_id
        )
        return admin

    async def audit_entries(
        self,
        admin: AdminContext,
        *,
        limit: int,
        before_id: int | None = None,
        changes_only: bool = False,
    ) -> AuditPage:
        """The newest audit entries first."""
        async with self._sessions() as session, session.begin():
            found = await audit_log.list_entries(
                session,
                admin,
                limit=rows_to_fetch(limit),
                before_id=before_id,
                changes_only=changes_only,
            )
        page, has_more = split_page(found, limit)
        return AuditPage(entries=page, next_before=page[-1].id if has_more else None)

    async def repositories(
        self, admin: AdminContext, *, limit: int, after_id: int | None = None
    ) -> AdminRepositoryPage:
        """Every repository CodeSage knows, across all accounts."""
        async with self._sessions() as session, session.begin():
            found = await admin_queries.list_all_repositories(
                session,
                admin,
                limit=rows_to_fetch(limit),
                after_id=after_id,
                current_version=self._text_version,
            )
        page, has_more = split_page(found, limit)
        return AdminRepositoryPage(
            repositories=page,
            next_after=page[-1].repository_id if has_more else None,
        )
