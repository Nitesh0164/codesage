"""``POST /webhooks/github``: the one door GitHub knocks on.

The route only moves bytes: it reads the raw body (with a size limit) and
hands it, with three headers, to the service. It answers 202 "Accepted":
the delivery was verified and recorded, the work happens later in the worker.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, status

from app.api.body import read_limited_body
from app.api.deps import get_webhook_body_limit, get_webhook_service
from app.api.rate_limits import limit_webhook
from app.github.webhook_events import DELIVERY_HEADER, EVENT_HEADER
from app.github.webhook_signature import SIGNATURE_HEADER
from app.services.webhooks import WebhookReceipt, WebhookService

router = APIRouter(tags=["webhooks"])


@router.post(
    "/webhooks/github",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(limit_webhook)],
)
async def github_webhook(
    request: Request,
    # Resolved before the body is read: an unconfigured endpoint answers 503
    # without accepting a single byte.
    service: Annotated[WebhookService, Depends(get_webhook_service)],
    body_limit: Annotated[int, Depends(get_webhook_body_limit)],
) -> WebhookReceipt:
    # No `body: SomeModel` parameter on purpose: FastAPI would parse the JSON
    # before the signature is checked.
    raw_body = await read_limited_body(request, body_limit)
    return await service.receive(
        raw_body=raw_body,
        signature=request.headers.get(SIGNATURE_HEADER),
        delivery_id=request.headers.get(DELIVERY_HEADER),
        event=request.headers.get(EVENT_HEADER),
    )
