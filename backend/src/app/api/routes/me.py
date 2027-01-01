"""``GET /api/v1/me``: who is signed in.

The frontend asks this once when it loads. The answer is everything it may
know about the session:

- the user's labels (ids, login name, display name, picture address),
- when the session ends at the latest,
- when the list of repositories the user may see was last confirmed with
  GitHub (``access_synced_at``; ``null`` until the first sync has finished,
  which normally takes a few seconds after sign-in),
- whether the user is an administrator (``is_admin``). This only tells the
  frontend whether to show the admin menu; it grants nothing. Every admin
  route makes its own check,
- the public name of the GitHub App (``github_app_slug``), for the link that
  installs it. ``null`` if it is not configured,
- the CSRF token it must send back as ``X-CSRF-Token`` with every request
  that changes something.

It never contains the session token, a GitHub token or a key. The CSRF
token is not a credential: without the HttpOnly session cookie it opens
nothing, and it cannot be turned back into the session token.

``Cache-Control: no-store``: the answer is personal and holds the CSRF
token, so neither the browser nor anything between it and CodeSage may keep
a copy.
"""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel

from app.api.deps import get_admin_service, get_current_user
from app.api.rate_limits import limit_user
from app.services.admin import AdminService
from app.services.sessions import SignedInUser

router = APIRouter(tags=["auth"], dependencies=[Depends(limit_user)])


class MeUser(BaseModel):
    id: int
    github_user_id: int
    login: str
    name: str | None
    avatar_url: str | None


class MeSession(BaseModel):
    expires_at: datetime


class MeResponse(BaseModel):
    user: MeUser
    session: MeSession
    csrf_token: str
    access_synced_at: datetime | None
    is_admin: bool
    github_app_slug: str | None


@router.get("/me", response_model=MeResponse)
async def me(
    request: Request,
    response: Response,
    user: Annotated[SignedInUser, Depends(get_current_user)],
    admins: Annotated[AdminService, Depends(get_admin_service)],
) -> MeResponse:
    response.headers["Cache-Control"] = "no-store"
    # Built field by field: nothing reaches the answer by accident.
    return MeResponse(
        user=MeUser(
            id=user.user_id,
            github_user_id=user.github_user_id,
            login=user.login,
            name=user.name,
            avatar_url=user.avatar_url,
        ),
        session=MeSession(expires_at=user.session_expires_at),
        csrf_token=user.csrf_token,
        access_synced_at=user.access_synced_at,
        is_admin=admins.is_admin(user),
        github_app_slug=request.app.state.settings.github_app_slug,
    )
