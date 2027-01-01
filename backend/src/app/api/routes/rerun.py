"""``POST /api/v1/repos/{repo_id}/runs/{run_id}/rerun``: review it again.

For whoever may write to the repository at GitHub. Everybody else, and for every run
that is not one of this repository: 404. There is no body.

202: a new run waits, and ``run_id`` is its id. A second click gets the same one. 409
says in ``code`` why not:

    run_not_repeatable    not failed and nothing left out, or a newer event came
    consent_required, reviews_off, quota_used_up
    conflict              the repository is being changed right now, try again

Like every changing request it passes the CSRF check while it is found out who the user
is (``app.api.deps.get_optional_user``).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel

from app.api.deps import get_current_user, get_request_record, get_rerun_service
from app.api.rate_limits import limit_user
from app.api.routes.repos import RepoId
from app.api.routes.runs import RunId
from app.services.consents import RequestRecord
from app.services.rerun import RerunService
from app.services.sessions import SignedInUser

router = APIRouter(tags=["runs"], dependencies=[Depends(limit_user)])


class RerunResponse(BaseModel):
    run_id: int


@router.post(
    "/repos/{repo_id}/runs/{run_id}/rerun",
    response_model=RerunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def rerun(
    repo_id: RepoId,
    run_id: RunId,
    response: Response,
    user: Annotated[SignedInUser, Depends(get_current_user)],
    service: Annotated[RerunService, Depends(get_rerun_service)],
    record: Annotated[RequestRecord, Depends(get_request_record)],
) -> RerunResponse:
    response.headers["Cache-Control"] = "no-store"
    repeated = await service.rerun(user, repo_id, run_id, request=record)
    return RerunResponse(run_id=repeated.run_id)
