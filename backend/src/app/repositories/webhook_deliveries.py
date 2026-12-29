"""Queries for the ``webhook_deliveries`` table.

Everything here runs inside the caller's transaction: the functions never
commit. They find and lock rows; the services decide what a row becomes.

Three of the functions lock rows with ``FOR UPDATE SKIP LOCKED``: "give me
the row unless another transaction is working on it right now". A worker
that finds a delivery taken moves on instead of waiting behind it.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.models import DeliveryStatus, WebhookDelivery
from app.repositories.context import SystemContext
from app.repositories.reviews import authorization_at_receipt

_QUEUED = DeliveryStatus.QUEUED.value


@dataclass(frozen=True)
class NewDelivery:
    """One verified arrival, as the API hands it over."""

    delivery_id: str
    event: str
    action: str | None
    github_installation_id: int | None
    github_repository_id: int | None
    payload: bytes
    payload_sha256: str
    received_at: datetime
    expires_at: datetime
    # The consent text in use, if what is authorized for the repository has
    # to be recorded with the event. None = the event needs no authorization.
    authorize_with: str | None


@dataclass(frozen=True)
class DeliveryOverview:
    """Counts and the newest rows, for the read-only command line report."""

    by_status: dict[str, int]
    payloads_held: int
    overdue: int
    oldest_queued_at: datetime | None
    latest: tuple[WebhookDelivery, ...]


def _require(ctx: SystemContext) -> None:
    if not isinstance(ctx, SystemContext):
        raise TypeError("a SystemContext is required")


async def lock_or_create_delivery(
    session: AsyncSession, ctx: SystemContext, new: NewDelivery
) -> tuple[WebhookDelivery, bool]:
    """Return the row of this delivery id, locked. True if it is new.

    ``INSERT ... ON CONFLICT DO NOTHING`` on the unique delivery id: of two
    requests that arrive at the same moment, PostgreSQL lets exactly one
    insert. The other waits until the first transaction ends, inserts
    nothing, and then reads the row the first one wrote.

    The same INSERT takes the authorization snapshot (see
    ``app.models.webhook_delivery``). A row that exists keeps the one of its
    first arrival.
    """
    _require(ctx)
    snapshot: dict[str, Any] = {}
    if (
        new.authorize_with is not None
        and new.github_installation_id is not None
        and new.github_repository_id is not None
    ):
        consent, switch_on = authorization_at_receipt(
            new.authorize_with,
            github_installation_id=new.github_installation_id,
            github_repository_id=new.github_repository_id,
        )
        snapshot = {
            "authorized_consent_id": consent,
            "authorized_switch_on_number": switch_on,
        }
    inserted = await session.execute(
        insert(WebhookDelivery)
        .values(
            delivery_id=new.delivery_id,
            event=new.event,
            action=new.action,
            github_installation_id=new.github_installation_id,
            github_repository_id=new.github_repository_id,
            status=_QUEUED,
            payload=new.payload,
            payload_sha256=new.payload_sha256,
            body_bytes=len(new.payload),
            received_at=new.received_at,
            expires_at=new.expires_at,
            # Due at once.
            next_attempt_at=new.received_at,
            **snapshot,
        )
        .on_conflict_do_nothing(index_elements=[WebhookDelivery.delivery_id])
        .returning(WebhookDelivery.id)
    )
    created = inserted.scalar_one_or_none() is not None
    row = (
        await session.execute(
            select(WebhookDelivery)
            .where(WebhookDelivery.delivery_id == new.delivery_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return row, created


async def lock_due_delivery(
    session: AsyncSession,
    ctx: SystemContext,
    delivery_id: str,
    *,
    now: datetime,
    max_attempts: int,
) -> WebhookDelivery | None:
    """Lock a delivery that may be started right now, or return None.

    None covers every reason not to start: unknown id, finished, not due
    yet (another worker has just started on it, or it waits for a retry),
    out of attempts, expired, or locked by another transaction.
    """
    _require(ctx)
    return (
        await session.execute(
            select(WebhookDelivery)
            .where(
                WebhookDelivery.delivery_id == delivery_id,
                WebhookDelivery.status == _QUEUED,
                WebhookDelivery.next_attempt_at <= now,
                WebhookDelivery.expires_at > now,
                WebhookDelivery.attempts < max_attempts,
            )
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def lock_attempt(
    session: AsyncSession, ctx: SystemContext, row_id: int, attempt: int
) -> WebhookDelivery | None:
    """Lock the delivery for the worker that started attempt ``attempt``.

    The attempt number works as a fencing token: if a newer attempt has
    started since, ``attempts`` no longer matches and the caller gets None
    instead of a row it must not touch any more. The payload is loaded here
    and nowhere else.
    """
    _require(ctx)
    return (
        await session.execute(
            select(WebhookDelivery)
            .options(undefer(WebhookDelivery.payload))
            .where(
                WebhookDelivery.id == row_id,
                WebhookDelivery.status == _QUEUED,
                WebhookDelivery.attempts == attempt,
            )
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def lock_overdue_deliveries(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    now: datetime,
    max_attempts: int,
    limit: int,
) -> list[WebhookDelivery]:
    """Waiting deliveries that must be given up: expired, or out of attempts.

    "Out of attempts" needs the due time to have passed as well: until then
    the last attempt may still be running.
    """
    _require(ctx)
    rows = await session.execute(
        select(WebhookDelivery)
        .where(
            WebhookDelivery.status == _QUEUED,
            or_(
                WebhookDelivery.expires_at <= now,
                and_(
                    WebhookDelivery.attempts >= max_attempts,
                    WebhookDelivery.next_attempt_at <= now,
                ),
            ),
        )
        .order_by(WebhookDelivery.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


async def due_delivery_ids(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    now: datetime,
    max_attempts: int,
    limit: int,
) -> list[str]:
    """Delivery ids that a worker may start now, the longest waiting first."""
    _require(ctx)
    rows = await session.execute(
        select(WebhookDelivery.delivery_id)
        .where(
            WebhookDelivery.status == _QUEUED,
            WebhookDelivery.next_attempt_at <= now,
            WebhookDelivery.expires_at > now,
            WebhookDelivery.attempts < max_attempts,
        )
        .order_by(WebhookDelivery.next_attempt_at, WebhookDelivery.id)
        .limit(limit)
    )
    return list(rows.scalars())


async def purge_finished_deliveries(
    session: AsyncSession, ctx: SystemContext, *, received_before: datetime
) -> int:
    """Delete finished rows that are older than the retention time."""
    _require(ctx)
    deleted = await session.execute(
        delete(WebhookDelivery)
        .where(
            WebhookDelivery.status != _QUEUED,
            WebhookDelivery.received_at < received_before,
        )
        .returning(WebhookDelivery.id)
    )
    return len(deleted.all())


async def get_delivery(
    session: AsyncSession, ctx: SystemContext, delivery_id: str
) -> WebhookDelivery | None:
    """One delivery, without its payload."""
    _require(ctx)
    return (
        await session.execute(
            select(WebhookDelivery).where(WebhookDelivery.delivery_id == delivery_id)
        )
    ).scalar_one_or_none()


async def delivery_overview(
    session: AsyncSession, ctx: SystemContext, *, now: datetime, latest: int
) -> DeliveryOverview:
    """Numbers and the newest rows. The payload column is never read."""
    _require(ctx)
    counts = await session.execute(
        select(WebhookDelivery.status, func.count()).group_by(WebhookDelivery.status)
    )
    by_status = {status: count for status, count in counts.all()}
    payloads_held = await session.scalar(
        select(func.count())
        .select_from(WebhookDelivery)
        .where(WebhookDelivery.payload.is_not(None))
    )
    overdue = await session.scalar(
        select(func.count())
        .select_from(WebhookDelivery)
        .where(WebhookDelivery.status == _QUEUED, WebhookDelivery.expires_at <= now)
    )
    oldest = await session.scalar(
        select(func.min(WebhookDelivery.received_at)).where(
            WebhookDelivery.status == _QUEUED
        )
    )
    rows = await session.execute(
        select(WebhookDelivery)
        .order_by(WebhookDelivery.received_at.desc(), WebhookDelivery.id.desc())
        .limit(latest)
    )
    return DeliveryOverview(
        by_status=by_status,
        payloads_held=payloads_held or 0,
        overdue=overdue or 0,
        oldest_queued_at=oldest,
        latest=tuple(rows.scalars()),
    )


async def delete_installation_deliveries(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    github_installation_id: int,
    delivery_ids: Sequence[str] | None = None,
) -> int:
    """Delete the delivery rows of ONE installation (the synthetic check).

    With ``delivery_ids``, only those of the installation's rows whose id
    is in the list. A row that names another installation is never deleted,
    whatever the list says.
    """
    _require(ctx)
    conditions = [WebhookDelivery.github_installation_id == github_installation_id]
    if delivery_ids is not None:
        conditions.append(WebhookDelivery.delivery_id.in_(list(delivery_ids)))
    deleted = await session.execute(
        delete(WebhookDelivery).where(*conditions).returning(WebhookDelivery.id)
    )
    return len(deleted.all())
