"""``/api/v1/repos``: the repositories the signed-in user may see.

    GET /api/v1/repos              a page of them, with the user's permission
    GET /api/v1/repos/{repo_id}    one of them

Both answer only from the user's own, fresh access (see
``app.services.repo_authz``). A repository the user may not see does not
exist as far as these routes are concerned: 404, the same for "no such
repository", "not yours" and "your access is too old to trust".

``repo_id`` is CodeSage's own id of the repository, not GitHub's.

``Cache-Control: no-store``: the answers are personal and change when
access changes; no browser or proxy may keep a copy.
"""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Response
from pydantic import BaseModel

from app.api.deps import get_current_user, get_repository_service
from app.api.rate_limits import limit_user
from app.services.repositories import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    RepositoryService,
    VisibleRepository,
)
from app.services.sessions import SignedInUser

router = APIRouter(
    prefix="/repos", tags=["repositories"], dependencies=[Depends(limit_user)]
)

# The largest id the database can hold. Anything above is not an id.
MAX_ID = 2**63 - 1

RepoId = Annotated[int, Path(ge=1, le=MAX_ID)]


class RepositoryItem(BaseModel):
    id: int
    github_repository_id: int
    full_name: str
    private: bool
    # The user's own role there: read, triage, write, maintain or admin.
    permission: str
    reviews_enabled: bool


class RepositoryList(BaseModel):
    repositories: list[RepositoryItem]
    # Send as ``after`` to get the next page. null = no more pages.
    next_after: int | None
    access_synced_at: datetime | None
    # false = the list is empty because access has not been confirmed with
    # GitHub recently, not because there are no repositories.
    access_is_fresh: bool


def _item(repository: VisibleRepository) -> RepositoryItem:
    # Built field by field: nothing reaches the answer by accident.
    return RepositoryItem(
        id=repository.repository_id,
        github_repository_id=repository.github_repository_id,
        full_name=repository.full_name,
        private=repository.private,
        permission=repository.permission.value,
        reviews_enabled=repository.reviews_enabled,
    )


@router.get("", response_model=RepositoryList)
async def list_repositories(
    response: Response,
    user: Annotated[SignedInUser, Depends(get_current_user)],
    service: Annotated[RepositoryService, Depends(get_repository_service)],
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    after: Annotated[int | None, Query(ge=1, le=MAX_ID)] = None,
) -> RepositoryList:
    response.headers["Cache-Control"] = "no-store"
    page = await service.list_for(user, limit=limit, after_id=after)
    return RepositoryList(
        repositories=[_item(repository) for repository in page.repositories],
        next_after=page.next_after,
        access_synced_at=page.access_synced_at,
        access_is_fresh=page.access_is_fresh,
    )


@router.get("/{repo_id}", response_model=RepositoryItem)
async def get_repository(
    repo_id: RepoId,
    response: Response,
    user: Annotated[SignedInUser, Depends(get_current_user)],
    service: Annotated[RepositoryService, Depends(get_repository_service)],
) -> RepositoryItem:
    response.headers["Cache-Control"] = "no-store"
    return _item(await service.get_for(user, repo_id))
