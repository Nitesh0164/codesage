"""``/api/v1/admin``: for administrators only.

    GET /api/v1/admin/audit-log       what administrators did, newest first
    GET /api/v1/admin/repositories    every repository, across all accounts

ONE dependency guards the whole router (``get_admin``, named once in
``APIRouter(dependencies=...)``): a route added to this file is behind the
check and in the audit log without doing anything for it. A test walks all
routes of the application and fails if an ``/admin`` route lacks it.

Everybody who is not an administrator gets 404 here, for every address
and every method, whether the address exists or not. That is what the
last route in this file is for.

Each route has a ``name``. It is what the audit log records as the action
(``admin.<what>.<verb>``), so it is part of the route's meaning and not a
label to rename at will.

No answer here contains a token, a session or a key.
"""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel

from app.api.deps import get_admin, get_admin_service
from app.api.rate_limits import limit_admin
from app.services.admin import (
    DEFAULT_PAGE_SIZE,
    AdminContext,
    AdminRepository,
    AdminService,
    AuditEntry,
)
from app.services.paging import MAX_PAGE_SIZE

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    # In this order: what is over the limit is not written to the audit log.
    dependencies=[Depends(limit_admin), Depends(get_admin)],
)

MAX_ID = 2**63 - 1

Limit = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]
Cursor = Annotated[int | None, Query(ge=1, le=MAX_ID)]


class AuditLogItem(BaseModel):
    id: int
    occurred_at: datetime
    actor_user_id: int
    actor_github_user_id: int
    action: str
    method: str
    route: str
    target_type: str | None
    target_id: int | None
    request_id: str


class AuditLogList(BaseModel):
    entries: list[AuditLogItem]
    # Send as ``before`` to get older entries. null = no more.
    next_before: int | None


class AdminRepositoryItem(BaseModel):
    id: int
    github_repository_id: int
    full_name: str
    private: bool
    reviews_enabled: bool
    sandbox_approved: bool
    removed: bool
    installation_id: int
    account_login: str
    installation_suspended: bool
    installation_uninstalled: bool


class AdminRepositoryList(BaseModel):
    repositories: list[AdminRepositoryItem]
    next_after: int | None


def _audit_item(entry: AuditEntry) -> AuditLogItem:
    return AuditLogItem(
        id=entry.id,
        occurred_at=entry.occurred_at,
        actor_user_id=entry.actor_user_id,
        actor_github_user_id=entry.actor_github_user_id,
        action=entry.action,
        method=entry.method,
        route=entry.route,
        target_type=entry.target_type,
        target_id=entry.target_id,
        request_id=entry.request_id,
    )


def _repository_item(repository: AdminRepository) -> AdminRepositoryItem:
    return AdminRepositoryItem(
        id=repository.repository_id,
        github_repository_id=repository.github_repository_id,
        full_name=repository.full_name,
        private=repository.private,
        reviews_enabled=repository.reviews_enabled,
        sandbox_approved=repository.sandbox_approved,
        removed=repository.removed,
        installation_id=repository.installation_id,
        account_login=repository.account_login,
        installation_suspended=repository.installation_suspended,
        installation_uninstalled=repository.installation_uninstalled,
    )


@router.get("/audit-log", response_model=AuditLogList, name="admin.audit_log.read")
async def read_audit_log(
    response: Response,
    admin: Annotated[AdminContext, Depends(get_admin)],
    service: Annotated[AdminService, Depends(get_admin_service)],
    limit: Limit = DEFAULT_PAGE_SIZE,
    before: Cursor = None,
) -> AuditLogList:
    response.headers["Cache-Control"] = "no-store"
    page = await service.audit_entries(admin, limit=limit, before_id=before)
    return AuditLogList(
        entries=[_audit_item(entry) for entry in page.entries],
        next_before=page.next_before,
    )


@router.get(
    "/repositories",
    response_model=AdminRepositoryList,
    name="admin.repositories.read",
)
async def read_repositories(
    response: Response,
    admin: Annotated[AdminContext, Depends(get_admin)],
    service: Annotated[AdminService, Depends(get_admin_service)],
    limit: Limit = DEFAULT_PAGE_SIZE,
    after: Cursor = None,
) -> AdminRepositoryList:
    response.headers["Cache-Control"] = "no-store"
    page = await service.repositories(admin, limit=limit, after_id=after)
    return AdminRepositoryList(
        repositories=[_repository_item(item) for item in page.repositories],
        next_after=page.next_after,
    )


# LAST on purpose: it matches every address and method under /admin that
# no route above took. Without it a wrong method on a real address would be
# answered with 405 by the framework, before any check, and so tell anybody
# that the address exists. With it such a request reaches the router's
# dependency like every other one: 404 for everybody who is not an admin.
@router.api_route(
    "/{rest:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
    include_in_schema=False,
    name="admin.unknown_address.request",
)
async def unknown_address() -> None:
    raise HTTPException(status_code=404)
