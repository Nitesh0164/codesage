"""``GET /api/v1/usage``: what the signed-in user's own GitHub account has used.

Reviews today and this month with the quota, and the money of this month with the
limit. There is no parameter: nobody can ask about somebody else. Days and months are
UTC. Money is a text, as in ``runs``.
"""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel

from app.api.deps import get_current_user, get_usage_view_service
from app.api.rate_limits import limit_user
from app.api.routes.runs import Usd
from app.services.sessions import SignedInUser
from app.services.usage_views import UsageViewService

router = APIRouter(tags=["usage"], dependencies=[Depends(limit_user)])


class OwnUsageResponse(BaseModel):
    # Whose numbers these are. An organisation has its own, which are not told here.
    account_login: str
    reviews_today: int
    reviews_per_day: int
    reviews_this_month: int
    reviews_per_month: int
    spent_usd: Usd
    # Calls under way: the most they can still cost.
    reserved_usd: Usd
    limit_usd: Usd
    day_ends_at: datetime
    month_ends_at: datetime


@router.get("/usage", response_model=OwnUsageResponse)
async def own_usage(
    response: Response,
    user: Annotated[SignedInUser, Depends(get_current_user)],
    service: Annotated[UsageViewService, Depends(get_usage_view_service)],
) -> OwnUsageResponse:
    response.headers["Cache-Control"] = "no-store"
    used = await service.own(user)
    return OwnUsageResponse(
        account_login=user.login,
        reviews_today=used.reviews_today,
        reviews_per_day=used.reviews_per_day,
        reviews_this_month=used.reviews_this_month,
        reviews_per_month=used.reviews_per_month,
        spent_usd=used.spent_usd,
        reserved_usd=used.reserved_usd,
        limit_usd=used.limit_usd,
        day_ends_at=used.day_ends_at,
        month_ends_at=used.month_ends_at,
    )
