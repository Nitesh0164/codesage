"""What was authorized when a pull request event arrived.

The INSERT that records the delivery also records the consent and the
switching on of the reviews that were in effect. Both are final, and an
event is covered only while both are still the ones in effect.
Everything here goes through the real intake and the real worker code.
"""

import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.models import ReviewRun
from app.services.consents import RequestRecord
from app.services.installations import InstallationSyncService
from app.services.pull_requests import PullRequestIntake
from app.services.review_quota import QuotaDefaults
from app.services.webhook_deliveries import DeliveryIntake, IntakeOutcome
from app.services.webhook_processing import WebhookProcessor, build_handlers
from support.accounts import SessionFactory
from support.authz import TwoTenants, two_tenants
from support.deliveries import change, delivery, envelope, finish
from support.installations import (
    INSTALLATION_ID,
    OTHER_INSTALLATION_ID,
    REPO_A,
    REPO_C,
    RecordingTokenCache,
)

ID = "delivery-0001"
REQUEST = RequestRecord(
    method="DELETE", route="/api/v1/repos/{repo_id}/consent", request_id="request-0001"
)
ALLOWED, NO_CONSENT, OFF = (
    "queued",
    "skipped_no_consent",
    "skipped_reviews_off",
)


@pytest.fixture
async def t(session_factory: SessionFactory) -> TwoTenants:
    return await two_tenants(session_factory)


@pytest.fixture
async def live(committing_sessions: SessionFactory) -> TwoTenants:
    return await two_tenants(committing_sessions)


# --- Steps. Each one takes a second. ----------------------------------------------


async def give(t: TwoTenants) -> None:
    await t.world.consent().give(t.alice, t.repo_a, accepted_version="v1")
    t.world.clock.advance(seconds=1)


async def withdraw(t: TwoTenants) -> None:
    await t.world.consent().withdraw(t.alice, t.repo_a, request=REQUEST)
    t.world.clock.advance(seconds=1)


async def enable(t: TwoTenants) -> None:
    await t.world.consent().enable_reviews(t.alice, t.repo_a)
    t.world.clock.advance(seconds=1)


async def disable(t: TwoTenants) -> None:
    await t.world.consent().disable_reviews(t.alice, t.repo_a)
    t.world.clock.advance(seconds=1)


async def arrive(
    t: TwoTenants,
    delivery_id: str = ID,
    *,
    event: str = "pull_request",
    installation_id: int | None = INSTALLATION_ID,
    repository_id: int | None = REPO_A,
) -> IntakeOutcome:
    label = envelope(
        delivery_id,
        event=event,
        installation_id=installation_id,
        repository_id=repository_id,
        received_at=t.world.clock(),
    )
    payload = {
        "action": "opened",
        "number": 7,
        "installation": {"id": installation_id},
        "repository": {"id": repository_id},
        "pull_request": {"number": 7},
    }
    outcome = await DeliveryIntake(t.world.factory, text_version="v1").record(
        label, json.dumps(payload).encode()
    )
    t.world.clock.advance(seconds=1)
    return outcome


async def process(t: TwoTenants, delivery_id: str = ID) -> str:
    await WebhookProcessor(
        t.world.factory,
        build_handlers(
            InstallationSyncService(RecordingTokenCache(), clock=t.world.clock),
            PullRequestIntake(text_version="v1", quota=QuotaDefaults(10, 30)),
        ),
        clock=t.world.clock,
    ).process(delivery_id)
    return str((await delivery(t.world.factory, delivery_id)).result)


async def snapshot(t: TwoTenants, delivery_id: str = ID) -> tuple[Any, Any]:
    row = await delivery(t.world.factory, delivery_id)
    return row.authorized_consent_id, row.authorized_switch_on_number


async def _scalar(t: TwoTenants, statement: str) -> Any:
    async with t.world.factory() as session:
        return (await session.execute(text(statement))).scalar_one()


# --- Every order of authorization and arrival -------------------------------------

_STEPS: dict[str, Callable[[TwoTenants], Awaitable[Any]]] = {
    "give": give,
    "withdraw": withdraw,
    "on": enable,
    "off": disable,
    "event": arrive,
}


@pytest.mark.parametrize(
    ("steps", "result"),
    [
        ("give on event", ALLOWED),
        ("event give on", NO_CONSENT),
        ("give event on", OFF),
        ("give on event off", OFF),
        ("give on event off on", OFF),
        ("give on off event on", OFF),
        ("give on off on event", ALLOWED),
        ("give on event withdraw", NO_CONSENT),
        ("give on event withdraw give", NO_CONSENT),
        ("give on event withdraw give on", NO_CONSENT),
        ("give on withdraw event give on", NO_CONSENT),
        ("give on withdraw give event on", OFF),
        ("give on withdraw give on event", ALLOWED),
        ("give event", OFF),
        ("event", NO_CONSENT),
    ],
)
async def test_an_event_is_covered_only_by_what_was_there_without_a_gap(
    t: TwoTenants, steps: str, result: str
) -> None:
    for step in steps.split():
        await _STEPS[step](t)

    assert await process(t) == result

    # An accepted run carries the snapshot along, a skipped one has none.
    async with t.world.factory() as session:
        runs = await session.execute(
            text(
                "SELECT status, authorized_consent_id, authorized_switch_on_number "
                "FROM review_runs"
            )
        )
        (run,) = [tuple(row) for row in runs]
    arrived_with = await snapshot(t)
    assert run == (result, *(arrived_with if result == ALLOWED else (None, None)))
    assert result != ALLOWED or None not in arrived_with


async def test_the_clocks_of_two_computers_do_not_matter(t: TwoTenants) -> None:
    """The API that takes the switch request is an hour BEHIND the one that
    takes webhooks, and off/on happens in the same instant as the event."""
    await give(t)
    await enable(t)
    await arrive(t)
    t.world.clock.advance(hours=-1)
    # Directly, since the service itself refuses "on" that soon after "off".
    for enabled in (False, True):
        await t.world.execute(
            "UPDATE repositories SET reviews_enabled = :on WHERE id = :id",
            on=enabled,
            id=t.repo_a,
        )
    t.world.clock.advance(hours=1)

    assert await process(t) == OFF


# --- What is recorded -------------------------------------------------------------


async def test_the_snapshot_names_the_consent_and_the_switching_on(
    t: TwoTenants,
) -> None:
    await give(t)
    await arrive(t, "delivery-off1")
    await enable(t)
    await disable(t)
    await enable(t)
    await arrive(t, "delivery-on02")

    consent = await _scalar(t, "SELECT id FROM repo_consents")
    assert await snapshot(t, "delivery-off1") == (consent, None)
    assert await snapshot(t, "delivery-on02") == (consent, 2)


@pytest.mark.parametrize(
    "arrival",
    [
        {"event": "push"},
        {"event": "installation"},
        {"installation_id": None},
        {"repository_id": None},
        # Another tenant's installation, or repository, with ours.
        {"installation_id": OTHER_INSTALLATION_ID},
        {"repository_id": REPO_C},
        {"repository_id": 999_999},
    ],
    ids=str,
)
async def test_nothing_is_authorized_for_anything_else(
    t: TwoTenants, arrival: dict[str, Any]
) -> None:
    await give(t)
    await enable(t)

    await arrive(t, **arrival)

    assert await snapshot(t) == (None, None)


async def test_the_snapshot_is_part_of_the_insert(
    live: TwoTenants, db_engine: AsyncEngine
) -> None:
    await give(live)
    await enable(live)
    seen: list[str] = []

    def note(c: Any, cursor: Any, statement: str, *rest: Any, **more: Any) -> None:
        seen.append(statement)

    sa_event.listen(db_engine.sync_engine, "before_cursor_execute", note)
    try:
        await arrive(live)
    finally:
        sa_event.remove(db_engine.sync_engine, "before_cursor_execute", note)

    (insert,) = [s for s in seen if "authorized_consent_id" in s and "INSERT" in s]
    assert insert.startswith("INSERT INTO webhook_deliveries")
    assert "repo_consents" in insert and "reviews_switch_on_number" in insert
    # No other statement asks about consent.
    assert [s for s in seen if "repo_consents" in s] == [insert]
    assert None not in await snapshot(live)


@pytest.mark.parametrize("committed_first", [True, False])
async def test_only_what_is_committed_counts(
    live: TwoTenants, committed_first: bool
) -> None:
    """A withdrawal is under way while the event arrives. The event does not
    wait. Either way it does not get through once the withdrawal is done."""
    await give(live)
    await enable(live)
    async with live.world.factory() as session:
        await session.begin()
        await session.execute(
            text(
                "UPDATE repo_consents SET revoked_at = granted_at, "
                "revoke_reason = 'superseded'"
            )
        )
        if committed_first:
            await session.commit()
            await arrive(live)
        else:
            await arrive(live)
            await session.commit()

    assert (await snapshot(live) == (None, None)) is committed_first
    assert await process(live) == NO_CONSENT


async def test_a_consent_under_way_does_not_cover_an_event_that_arrives(
    live: TwoTenants,
) -> None:
    """The gap of the five seconds: the consent carries a time BEFORE the
    event, and is committed after it."""
    await give(live)
    await enable(live)
    await withdraw(live)
    async with live.world.factory() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO repo_consents (repository_id, installation_id, "
                "granted_by_user_id, granted_by_github_user_id, "
                "consent_text_version, granted_at) SELECT repository_id, "
                "installation_id, granted_by_user_id, granted_by_github_user_id, "
                "'v1', :early FROM repo_consents"
            ),
            {"early": live.world.clock()},
        )
        live.world.clock.advance(minutes=1)
        await arrive(live)

    assert await _scalar(
        live,
        "SELECT c.granted_at < d.received_at FROM repo_consents c, "
        "webhook_deliveries d WHERE c.revoked_at IS NULL",
    )
    assert await process(live) == NO_CONSENT


async def test_another_consent_with_an_early_time_covers_nothing(
    t: TwoTenants,
) -> None:
    """The consent of the snapshot ended. The one that counts now carries a
    time from before the event (a slow or wrong clock), so only its id tells
    the two apart."""
    await give(t)
    await enable(t)
    early = t.world.clock()
    t.world.clock.advance(seconds=1)
    await arrive(t)
    await withdraw(t)
    await t.world.execute(
        "INSERT INTO repo_consents (repository_id, installation_id, "
        "granted_by_user_id, granted_by_github_user_id, consent_text_version, "
        "granted_at) SELECT repository_id, installation_id, granted_by_user_id, "
        "granted_by_github_user_id, 'v1', :early FROM repo_consents LIMIT 1",
        early=early,
    )

    assert await process(t) == NO_CONSENT


# --- And it is final --------------------------------------------------------------


@pytest.mark.parametrize(
    "assignment",
    [
        "authorized_consent_id = 1",
        "authorized_consent_id = NULL, authorized_switch_on_number = NULL",
        "authorized_switch_on_number = 99",
        "authorized_switch_on_number = NULL",
        "received_at = received_at + interval '1 second'",
        # What it is about cannot be exchanged under it either.
        "delivery_id = 'delivery-0002'",
        "event = 'push'",
        "action = 'closed'",
        "github_installation_id = 5151",
        "github_repository_id = 703",
        "payload_sha256 = repeat('b', 64)",
    ],
)
async def test_the_database_refuses_to_change_it(
    t: TwoTenants, assignment: str
) -> None:
    # A first consent that ended, so that 1 is not the id of the present one.
    await give(t)
    await withdraw(t)
    await give(t)
    await enable(t)
    await arrive(t)
    before = await snapshot(t)
    if assignment == "authorized_consent_id = 1":
        assignment = "authorized_consent_id = authorized_consent_id - 1"

    async with t.world.factory() as session:
        with pytest.raises(IntegrityError, match="recorded at receipt is final"):
            await session.execute(
                text(f"UPDATE webhook_deliveries SET {assignment}")  # noqa: S608
            )

    assert await snapshot(t) == before


async def test_a_snapshot_cannot_be_added_later(t: TwoTenants) -> None:
    await arrive(t)

    async with t.world.factory() as session:
        with pytest.raises(IntegrityError, match="recorded at receipt is final"):
            await session.execute(
                text("UPDATE webhook_deliveries SET authorized_consent_id = 1")
            )


async def test_a_switch_without_a_consent_is_refused(t: TwoTenants) -> None:
    await arrive(t)
    async with t.world.factory() as session:
        with pytest.raises(IntegrityError, match="no_switch_without_consent"):
            await session.execute(
                text(
                    "INSERT INTO webhook_deliveries (delivery_id, event, "
                    "payload_sha256, body_bytes, status, received_at, expires_at, "
                    "finished_at, result, authorized_switch_on_number) VALUES "
                    "('delivery-9999', 'pull_request', repeat('a', 64), 1, "
                    "'processed', now(), now(), now(), 'x', 1)"
                )
            )


async def test_a_redelivery_does_not_renew_it(t: TwoTenants) -> None:
    assert await arrive(t) is IntakeOutcome.NEW
    await give(t)
    await enable(t)

    # Still waiting, then given up and queued again by the redelivery.
    await arrive(t)
    await change(t.world.factory, ID, "attempts = 5, error_type = 'ConnectionError'")
    await finish(t.world.factory, ID, "dead", "attempts_exhausted")
    assert await arrive(t) is IntakeOutcome.REQUEUED

    assert await snapshot(t) == (None, None)
    assert await process(t) == NO_CONSENT


async def test_a_redelivery_does_not_lose_it(t: TwoTenants) -> None:
    await give(t)
    await enable(t)
    await arrive(t)
    before = await snapshot(t)
    await change(t.world.factory, ID, "attempts = 5, error_type = 'ConnectionError'")
    await finish(t.world.factory, ID, "dead", "attempts_exhausted")

    assert await arrive(t) is IntakeOutcome.REQUEUED

    assert await snapshot(t) == before != (None, None)
    assert await process(t) == ALLOWED


# --- The number of the switching on -----------------------------------------------


async def test_the_database_counts_and_nobody_else(t: TwoTenants) -> None:
    number = (
        "SELECT reviews_switch_on_number FROM repositories "  # noqa: S608
        f"WHERE id = {t.repo_a}"
    )
    assert await _scalar(t, number) == 0
    await give(t)
    await enable(t)
    await enable(t)
    assert await _scalar(t, number) == 1
    for value in (0, 7):
        await t.world.execute(
            "UPDATE repositories SET reviews_switch_on_number = :n", n=value
        )
        assert await _scalar(t, number) == 1
    await disable(t)
    assert await _scalar(t, number) == 1
    await enable(t)
    assert await _scalar(t, number) == 2


async def test_a_skipped_event_is_recorded_as_before(t: TwoTenants) -> None:
    await give(t)
    await enable(t)
    await arrive(t)
    await disable(t)
    await enable(t)
    await process(t)

    async with t.world.factory() as session:
        run = await session.get(
            ReviewRun, await _scalar(t, "SELECT id FROM review_runs")
        )
    assert run is not None
    assert (run.delivery_id, run.status, run.pull_request_number) == (ID, OFF, 7)
