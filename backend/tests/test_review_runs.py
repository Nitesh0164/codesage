"""The gate for an event that waited, and the record of skipped events.

The real data layer on PostgreSQL. Consent, transfers, removals and
suspensions go through the real handlers and services; GitHub is a
stand-in.

The world of ``support.authz.two_tenants``:

    installation 4242: repositories 701, 702     installation 5151: 703
    ALICE: 701 admin, 702 read                   BOB: 703 write

Three rules are at stake:

- The consent must have been there when the event ARRIVED and must still
  count when it is processed. One given in between lets nothing through.
- A repository that changed owner keeps its row. Neither owner is ever
  shown a run from the other's time.
- A pull request event takes no lock a withdrawal would have to wait for.
"""

import ast
import asyncio
import dataclasses
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.auth.permissions import Permission
from app.core import consent_text
from app.core.errors import NotFoundError
from app.models import ReviewRun, ReviewRunStatus
from app.repositories import review_runs, reviews
from app.repositories.context import StaleGrantError, SystemContext, UserContext
from app.repositories.reviews import EventGate, ReceivedEvent, ReviewGate
from app.services.consents import RequestRecord
from app.services.sessions import SignedInUser
from app.services.synthetic import (
    SYNTHETIC_ACCOUNT_ID,
    SYNTHETIC_ACCOUNT_LOGIN,
    SYNTHETIC_INSTALLATION_ID,
    SYNTHETIC_REPOSITORY_IDS,
    SyntheticRecords,
)
from support.access import MAX_AGE
from support.accounts import SessionFactory
from support.authz import NO_SUCH_ID, TwoTenants, two_tenants
from support.budget import BUDGET_GUARDS, BUDGET_TABLES
from support.consent import put_text_into_force
from support.database import (
    APP_TABLES,
    downgrade_test_database,
    upgrade_test_database,
)
from support.installations import (
    INSTALLATION_ID,
    OTHER_INSTALLATION_ID,
    REPO_A,
    REPO_B,
    REPO_C,
    at,
    envelope,
    installation_payload,
    repositories_payload,
)

TEST = SystemContext("review_runs_tests")
V1, V2 = "v1", "v2"
MOMENT = timedelta(microseconds=1)
NO_CONSENT = ReviewRunStatus.SKIPPED_NO_CONSENT
REVIEWS_OFF = ReviewRunStatus.SKIPPED_REVIEWS_OFF
REQUEST = RequestRecord(
    method="DELETE", route="/api/v1/repos/{repo_id}/consent", request_id="request-0001"
)

SOURCE_DIR = Path(__file__).resolve().parents[1] / "src" / "app"
RUNS = "repositories/review_runs.py"
FINDINGS = "repositories/findings.py"
LEDGER = "repositories/usage_ledger.py"
RUN_INTAKE = "repositories/review_intake.py"
RUN_WORK = "repositories/run_processing.py"
REVIEWS = "repositories/reviews.py"


@pytest.fixture
async def t(session_factory: SessionFactory) -> TwoTenants:
    return await two_tenants(session_factory)


@pytest.fixture
async def live(committing_sessions: SessionFactory) -> TwoTenants:
    """The same world, in sessions that really commit."""
    return await two_tenants(committing_sessions)


@pytest.fixture
def a_second_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """For this test only, a text "v2" is registered next to "v1"."""
    v1 = consent_text.CONSENT_TEXTS[V1]
    monkeypatch.setattr(
        consent_text,
        "CONSENT_TEXTS",
        {V1: v1, V2: dataclasses.replace(v1, version=V2)},
    )


# --- Helpers ---------------------------------------------------------------------


async def _give(t: TwoTenants, *, version: str = V1) -> datetime:
    """Alice consents for 701. Returns the moment."""
    await t.world.consent(version=version).give(
        t.alice, t.repo_a, accepted_version=version
    )
    return t.world.clock()


async def _enable(t: TwoTenants, *, version: str = V1) -> None:
    await t.world.consent(version=version).enable_reviews(t.alice, t.repo_a)


async def _withdraw(t: TwoTenants) -> None:
    await t.world.consent().withdraw(t.alice, t.repo_a, request=REQUEST)


async def _authorized_now(
    session: AsyncSession, repository: int = REPO_A
) -> tuple[int | None, int]:
    """The open consent, if any, and the number of the last switching on."""
    found = await session.execute(
        text(
            "SELECT c.id, r.reviews_switch_on_number FROM repositories r "
            "LEFT JOIN repo_consents c "
            "ON c.repository_id = r.id AND c.revoked_at IS NULL "
            "WHERE r.github_repository_id = :id"
        ),
        {"id": repository},
    )
    row = found.one_or_none()
    return (None, 0) if row is None else (row[0], row[1])


async def _ask(
    t: TwoTenants,
    received_at: datetime,
    *,
    installation: int = INSTALLATION_ID,
    repository: int = REPO_A,
    version: str = V1,
) -> EventGate | None:
    """The gate about an event whose snapshot names whatever is there NOW.

    So the snapshot never decides here; the other conditions do. What it
    decides is in ``test_authorization_snapshot.py``."""
    async with t.world.factory() as session, session.begin():
        now = await _authorized_now(session, repository)
        return await reviews.review_gate_for_event(
            session,
            TEST,
            github_installation_id=installation,
            github_repository_id=repository,
            event=ReceivedEvent(received_at, *now),
            current_version=version,
        )


async def _gate(t: TwoTenants, received_at: datetime, **event: Any) -> ReviewGate:
    """The answer about a repository that is there."""
    found = await _ask(t, received_at, **event)
    assert found is not None
    return found.gate


async def _installation(t: TwoTenants, github_id: int = INSTALLATION_ID) -> int:
    """CodeSage's own id of an installation."""
    async with t.world.factory() as session:
        found = await session.execute(
            text("SELECT id FROM installations WHERE github_installation_id = :id"),
            {"id": github_id},
        )
        return int(found.scalar_one())


async def _record(
    t: TwoTenants,
    delivery_id: str,
    *,
    repository: int = REPO_A,
    installation: int = INSTALLATION_ID,
    number: int = 7,
    status: ReviewRunStatus = NO_CONSENT,
) -> bool:
    """What the intake does: ask the gate, then record with the two ids
    the gate's own statement returned."""
    received_at = t.world.clock()
    found = await _ask(t, received_at, repository=repository, installation=installation)
    assert found is not None
    async with t.world.factory() as session, session.begin():
        return await review_runs.record_skipped_run(
            session,
            TEST,
            repository_id=found.repository_id,
            installation_id=found.installation_id,
            delivery_id=delivery_id,
            pull_request_number=number,
            status=status,
            event_received_at=received_at,
        )


async def _stored(t: TwoTenants) -> list[ReviewRun]:
    async with t.world.factory() as session:
        found = await session.execute(select(ReviewRun).order_by(ReviewRun.id))
        return list(found.scalars())


async def _seen_by(
    t: TwoTenants,
    user: SignedInUser,
    repository_id: int | None = None,
    *,
    limit: int = 50,
) -> list[str]:
    """The delivery ids of the runs this user is shown, in that order."""
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, user, repository_id or t.repo_a, Permission.READ
        )
        runs = await review_runs.list_runs(session, grant, limit=limit)
        return [run.delivery_id for run in runs]


async def _move_to(t: TwoTenants, installation_id: int, minute: float) -> None:
    """701 is transferred: it is "added" to the installation."""
    await t.world.events().on_installation_repositories(
        envelope(
            "installation_repositories",
            "added",
            at(minute),
            installation_id=installation_id,
        ),
        repositories_payload(
            "added", at(minute), REPO_A, installation_id=installation_id
        ),
    )


async def _remove(t: TwoTenants) -> None:
    await t.world.events().on_installation_repositories(
        envelope("installation_repositories", "removed", at(5)),
        repositories_payload("removed", at(5), REPO_A),
    )


async def _suspend(t: TwoTenants) -> None:
    await t.world.events().on_installation(
        envelope("installation", "suspend", at(5)),
        installation_payload("suspend", at(5), suspended_at=at(5)),
    )


async def _uninstall(t: TwoTenants) -> None:
    await t.world.events().on_installation(
        envelope("installation", "deleted", at(5)),
        installation_payload("deleted", at(5)),
    )


async def _bob_gets_701(t: TwoTenants) -> None:
    """701 is transferred to Bob's installation, and both are synced."""
    await _move_to(t, OTHER_INSTALLATION_ID, 5)
    t.world.clock.advance(seconds=1)
    await t.world.sync(t.alice, i4242={REPO_B: "read"})
    await t.world.sync(t.bob, i5151={REPO_A: "admin", REPO_C: "write"})


async def _alice_gets_it_back(t: TwoTenants) -> None:
    await _move_to(t, INSTALLATION_ID, 6)
    t.world.clock.advance(seconds=1)
    await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: "read"})
    await t.world.sync(t.bob, i5151={REPO_C: "write"})


# --- The gate for an event: the consent and the moment of arrival ---------------------


async def test_an_event_of_a_repository_that_never_consented_is_refused(
    t: TwoTenants,
) -> None:
    found = await _ask(t, t.world.clock())

    assert found == EventGate(
        repository_id=t.repo_a,
        installation_id=await _installation(t),
        gate=ReviewGate.NO_CONSENT,
    )


async def test_an_event_after_the_consent_is_let_through_once_reviews_are_on(
    t: TwoTenants,
) -> None:
    given_at = await _give(t)

    # Consent alone: the switch is still off, and that is what is said.
    assert await _gate(t, given_at + MOMENT) is ReviewGate.SWITCHED_OFF
    await _enable(t)
    assert await _ask(t, given_at + MOMENT) == EventGate(
        repository_id=t.repo_a,
        installation_id=await _installation(t),
        gate=ReviewGate.ALLOWED,
    )
    # Of the other repositories nothing is said by that.
    assert await _gate(t, given_at + MOMENT, repository=REPO_B) is ReviewGate.NO_CONSENT


@pytest.mark.parametrize(
    "earlier",
    [timedelta(0), MOMENT, timedelta(hours=3)],
    ids=["the same instant", "a moment before", "hours before"],
)
async def test_a_consent_that_is_not_older_than_the_event_is_no_consent_for_it(
    t: TwoTenants, earlier: timedelta
) -> None:
    given_at = await _give(t)
    await _enable(t)

    # Reviews of this repository are on; this event came too early for it.
    assert await _gate(t, given_at + MOMENT) is ReviewGate.ALLOWED
    assert await _gate(t, given_at - earlier) is ReviewGate.NO_CONSENT


async def test_a_withdrawn_consent_counts_for_no_event(t: TwoTenants) -> None:
    given_at = await _give(t)
    await _enable(t)
    t.world.clock.advance(minutes=1)
    await _withdraw(t)

    # Not even for one that arrived while the consent was there.
    for received_at in (given_at + MOMENT, t.world.clock(), t.world.clock() + MOMENT):
        assert await _gate(t, received_at) is ReviewGate.NO_CONSENT


async def test_consenting_again_does_not_let_through_what_was_waiting(
    t: TwoTenants,
) -> None:
    given_at = await _give(t)
    await _enable(t)
    t.world.clock.advance(minutes=1)
    while_consented = t.world.clock()
    t.world.clock.advance(minutes=1)
    await _withdraw(t)
    t.world.clock.advance(minutes=1)
    in_between = t.world.clock()
    t.world.clock.advance(minutes=1)
    again_at = await _give(t)
    await _enable(t)

    # Everything that arrived before the new consent stays refused: what
    # came under the first one as well as what came without any.
    for received_at in (given_at + MOMENT, while_consented, in_between, again_at):
        assert await _gate(t, received_at) is ReviewGate.NO_CONSENT
    # The new consent is for what comes after it.
    assert await _gate(t, again_at + MOMENT) is ReviewGate.ALLOWED


@pytest.mark.usefixtures("a_second_text")
async def test_a_consent_for_an_older_text_counts_for_no_event(t: TwoTenants) -> None:
    given_at = await _give(t)
    await _enable(t)
    later = given_at + timedelta(minutes=1)

    assert await _gate(t, later) is ReviewGate.ALLOWED
    # The text was changed: the open consent and the switch are as before.
    assert await _gate(t, later, version=V2) is ReviewGate.NO_CONSENT


@pytest.mark.usefixtures("a_second_text")
async def test_accepting_a_new_text_does_not_let_through_what_was_waiting(
    t: TwoTenants,
) -> None:
    given_at = await _give(t)
    await _enable(t)
    t.world.clock.advance(minutes=1)
    waiting_since = t.world.clock()
    t.world.clock.advance(minutes=1)
    await put_text_into_force(t.world.factory, V2)
    new_at = await _give(t, version=V2)
    # Switching on is refused at the very moment a consent was replaced.
    t.world.clock.advance(seconds=1)
    await _enable(t, version=V2)

    for version in (V1, V2):
        for received_at in (given_at + MOMENT, waiting_since, new_at):
            assert (
                await _gate(t, received_at, version=version) is ReviewGate.NO_CONSENT
            ), (version, received_at)
    assert await _gate(t, new_at + MOMENT, version=V2) is ReviewGate.ALLOWED


async def test_switching_off_stops_an_event_that_was_waiting(t: TwoTenants) -> None:
    given_at = await _give(t)
    await _enable(t)
    await t.world.consent().disable_reviews(t.alice, t.repo_a)

    assert await _gate(t, given_at + MOMENT) is ReviewGate.SWITCHED_OFF
    # Without a consent for the event, the switch is not mentioned.
    assert await _gate(t, given_at) is ReviewGate.NO_CONSENT


# --- The gate for an event: whose repository is it now? -------------------------------


@pytest.mark.parametrize(
    "ending",
    [_remove, _suspend, _uninstall],
    ids=["removed", "suspended", "uninstalled"],
)
async def test_an_event_of_an_installation_that_lost_the_repository_is_refused(
    t: TwoTenants, ending: Any
) -> None:
    given_at = await _give(t)
    await _enable(t)

    await ending(t)

    # The rows are still there, so there is something to record it under.
    assert await _ask(t, given_at + MOMENT) == EventGate(
        repository_id=t.repo_a,
        installation_id=await _installation(t),
        gate=ReviewGate.NO_CONSENT,
    )


@pytest.mark.parametrize(
    "state",
    [
        "UPDATE repositories SET removed_at = now(), reviews_enabled = false "
        "WHERE github_repository_id = 701",
        "UPDATE installations SET suspended_at = now() "
        "WHERE github_installation_id = 4242",
        "UPDATE installations SET uninstalled_at = now() "
        "WHERE github_installation_id = 4242",
    ],
    ids=["removed", "suspended", "uninstalled"],
)
async def test_the_gate_sees_that_state_even_if_the_consent_was_left_open(
    t: TwoTenants, state: str
) -> None:
    given_at = await _give(t)
    await _enable(t)

    # Past every handler: nobody ended the consent.
    await t.world.execute(state)

    assert await _gate(t, given_at + MOMENT) is ReviewGate.NO_CONSENT


async def test_after_a_transfer_the_event_of_the_former_owner_finds_nothing(
    t: TwoTenants,
) -> None:
    given_at = await _give(t)
    await _enable(t)
    received_at = given_at + MOMENT

    await _move_to(t, OTHER_INSTALLATION_ID, 5)

    assert await _ask(t, received_at) is None
    # Under its new installation it is known, and has no consent.
    assert await _ask(t, received_at, installation=OTHER_INSTALLATION_ID) == EventGate(
        repository_id=t.repo_a,
        installation_id=await _installation(t, OTHER_INSTALLATION_ID),
        gate=ReviewGate.NO_CONSENT,
    )


async def test_a_transfer_and_back_lets_no_event_through(t: TwoTenants) -> None:
    given_at = await _give(t)
    await _enable(t)

    await _move_to(t, OTHER_INSTALLATION_ID, 5)
    await _move_to(t, INSTALLATION_ID, 6)

    # The same place as before. The consent ended on the way.
    assert await _gate(t, given_at + MOMENT) is ReviewGate.NO_CONSENT


async def test_an_event_that_names_somebody_elses_installation_finds_nothing(
    t: TwoTenants,
) -> None:
    given_at = await _give(t)
    await _enable(t)

    for installation, repository in (
        (OTHER_INSTALLATION_ID, REPO_A),
        (NO_SUCH_ID, REPO_A),
        (INSTALLATION_ID, REPO_C),
        (INSTALLATION_ID, NO_SUCH_ID),
        # Our own ids are not GitHub's.
        (INSTALLATION_ID, t.repo_a),
    ):
        found = await _ask(
            t, given_at + MOMENT, installation=installation, repository=repository
        )
        assert found is None, (installation, repository)


@pytest.mark.parametrize("moment", [None, "2026-12-28", 0, datetime(2026, 12, 28)])
async def test_the_gate_refuses_an_event_without_a_moment(
    t: TwoTenants, moment: Any
) -> None:
    # Otherwise the age of the consent would quietly not be looked at.
    await _give(t)
    await _enable(t)

    with pytest.raises(ValueError, match="moment the event was received"):
        await _ask(t, moment)


async def test_the_gate_without_an_event_still_ignores_the_age_of_the_consent(
    t: TwoTenants,
) -> None:
    await _give(t)
    await _enable(t)

    async with t.world.factory() as session, session.begin():
        assert (
            await reviews.review_gate_for_repository(
                session, TEST, t.repo_a, current_version=V1
            )
            is ReviewGate.ALLOWED
        )


# --- Recording ------------------------------------------------------------------------


async def test_a_skipped_event_is_recorded_with_ids_a_number_and_a_word(
    t: TwoTenants,
) -> None:
    assert await _record(t, "delivery-a", number=12, status=REVIEWS_OFF) is True

    (run,) = await _stored(t)
    assert (
        run.repository_id,
        run.installation_id,
        run.delivery_id,
        run.pull_request_number,
        run.status,
        run.event_received_at,
    ) == (
        t.repo_a,
        await _installation(t),
        "delivery-a",
        12,
        "skipped_reviews_off",
        t.world.clock(),
    )
    assert run.created_at is not None


async def test_the_same_delivery_twice_is_one_run_and_the_first_one_stays(
    t: TwoTenants,
) -> None:
    assert await _record(t, "delivery-a", number=12) is True
    t.world.clock.advance(minutes=1)

    # Whatever the second attempt would have written.
    again = await _record(t, "delivery-a", number=99, status=REVIEWS_OFF)

    assert again is False
    (run,) = await _stored(t)
    assert (run.pull_request_number, run.status) == (12, "skipped_no_consent")
    assert run.event_received_at == t.world.clock() - timedelta(minutes=1)
    # Another delivery about the same pull request is another run.
    assert await _record(t, "delivery-b", number=12) is True
    assert len(await _stored(t)) == 2


async def test_the_same_delivery_at_the_same_moment_is_one_run(
    live: TwoTenants,
) -> None:
    results = await asyncio.wait_for(
        asyncio.gather(*[_record(live, "delivery-a") for _ in range(5)]), timeout=30
    )

    assert sorted(results) == [False, False, False, False, True]
    assert len(await _stored(live)) == 1


async def test_a_run_whose_transaction_fails_is_not_there(live: TwoTenants) -> None:
    async def recorded_and_then_lost() -> None:
        async with live.world.factory() as session, session.begin():
            assert await review_runs.record_skipped_run(
                session,
                TEST,
                repository_id=live.repo_a,
                installation_id=await _installation(live),
                delivery_id="delivery-a",
                pull_request_number=7,
                status=NO_CONSENT,
                event_received_at=live.world.clock(),
            )
            raise ConnectionError("the worker died")

    with pytest.raises(ConnectionError):
        await recorded_and_then_lost()

    # It never commits by itself; the next attempt starts from nothing.
    assert await _stored(live) == []
    assert await _record(live, "delivery-a") is True


def _insert(**overrides: str) -> str:
    values = {
        "repository_id": "(SELECT min(id) FROM repositories)",
        "installation_id": "(SELECT min(id) FROM installations)",
        "delivery_id": "'by-hand'",
        "pull_request_number": "1",
        "status": "'skipped_no_consent'",
        "event_received_at": "now()",
        **overrides,
    }
    # Fixed texts of this file; nothing a user typed gets in here.
    columns, written = ", ".join(values), ", ".join(values.values())
    return f"INSERT INTO review_runs ({columns}) VALUES ({written})"  # noqa: S608


_AUTHORIZED = {
    "authorized_consent_id": "1",
    "authorized_switch_on_number": "1",
}


@pytest.mark.parametrize(
    ("change", "refused_by"),
    [
        ({"status": "'allowed'", **_AUTHORIZED}, "ck_review_runs_status_known"),
        ({"status": "''", **_AUTHORIZED}, "ck_review_runs_status_known"),
        ({"status": "'queued'"}, "ck_review_runs_a_review_was_authorized"),
        ({"pull_request_number": "0"}, "ck_review_runs_pull_request_number_positive"),
        ({"pull_request_number": "-1"}, "ck_review_runs_pull_request_number_positive"),
        ({"repository_id": "0"}, "fk_review_runs_repository_id_repositories"),
        ({"installation_id": "0"}, "fk_review_runs_installation_id_installations"),
        ({"delivery_id": "'taken'"}, "uq_review_runs_delivery_id"),
        *[
            ({column: "NULL"}, f'"{column}"')
            for column in (
                "repository_id",
                "installation_id",
                "delivery_id",
                "pull_request_number",
                "status",
                "event_received_at",
                "created_at",
            )
        ],
    ],
    ids=lambda value: "=".join([*value.items()][0]) if isinstance(value, dict) else "",
)
async def test_the_database_refuses_a_run_that_makes_no_sense(
    t: TwoTenants, change: dict[str, str], refused_by: str
) -> None:
    await t.world.execute(_insert(delivery_id="'taken'"))

    async with t.world.factory() as session:
        with pytest.raises(IntegrityError, match=refused_by):
            await session.execute(text(_insert(**change)))


async def test_the_database_refuses_a_delivery_id_that_is_too_long(
    t: TwoTenants,
) -> None:
    async with t.world.factory() as session:
        with pytest.raises(DBAPIError, match="too long"):
            await session.execute(text(_insert(delivery_id=f"'{'x' * 65}'")))


class _Pretender(SystemContext):
    pass


@pytest.mark.parametrize(
    "ctx",
    [None, 1, "github_webhook", object(), UserContext(1), _Pretender("a subclass")],
    ids=["nothing", "number", "text", "object", "user", "subclass"],
)
async def test_only_the_system_asks_for_an_event_and_records(ctx: Any) -> None:
    # `None` as the session: the refusal comes before the database is used.
    session: Any = None
    with pytest.raises(TypeError, match="a SystemContext is required"):
        await reviews.review_gate_for_event(
            session,
            ctx,
            github_installation_id=1,
            github_repository_id=1,
            event=ReceivedEvent(at(0), 1, 1),
            current_version=V1,
        )
    with pytest.raises(TypeError, match="a SystemContext is required"):
        await review_runs.record_skipped_run(
            session,
            ctx,
            repository_id=1,
            installation_id=1,
            delivery_id="x",
            pull_request_number=1,
            status=NO_CONSENT,
            event_received_at=at(0),
        )


# --- Reading: one tenant's runs only --------------------------------------------------


async def test_a_user_is_shown_the_runs_of_that_repository_newest_first(
    t: TwoTenants,
) -> None:
    await _record(t, "a-1")
    await _record(t, "b-1", repository=REPO_B)
    await _record(t, "a-2")
    await _record(t, "c-1", repository=REPO_C, installation=OTHER_INSTALLATION_ID)
    await _record(t, "a-3")

    assert await _seen_by(t, t.alice) == ["a-3", "a-2", "a-1"]
    # "read" is enough, and other repositories' runs never show.
    assert await _seen_by(t, t.alice, t.repo_b) == ["b-1"]
    assert await _seen_by(t, t.bob, t.repo_c) == ["c-1"]
    for user, repository_id in ((t.bob, t.repo_a), (t.alice, t.repo_c)):
        with pytest.raises(NotFoundError):
            await _seen_by(t, user, repository_id)


async def test_a_page_holds_the_newest_and_no_more_than_asked_for(
    t: TwoTenants,
) -> None:
    for number in range(1, 5):
        await _record(t, f"a-{number}")

    assert await _seen_by(t, t.alice, limit=1) == ["a-4"]
    assert await _seen_by(t, t.alice, limit=3) == ["a-4", "a-3", "a-2"]
    assert len(await _seen_by(t, t.alice, limit=review_runs.MAX_ROWS)) == 4
    for limit in (0, -1, review_runs.MAX_ROWS + 1, True, "5", None):
        with pytest.raises(ValueError, match="limit is out of range"):
            await _seen_by(t, t.alice, limit=limit)  # type: ignore[arg-type]


async def test_a_new_owner_never_sees_the_runs_of_the_former_one(
    t: TwoTenants,
) -> None:
    await _record(t, "alices-1")
    await _record(t, "alices-2")

    await _bob_gets_701(t)

    # The same repository row, and nothing of its past.
    assert await _seen_by(t, t.bob) == []
    # The former owner is told that there is no such repository.
    with pytest.raises(NotFoundError):
        await _seen_by(t, t.alice)
    await _record(t, "bobs-1", installation=OTHER_INSTALLATION_ID)
    assert await _seen_by(t, t.bob) == ["bobs-1"]
    # Nothing was deleted and nothing re-labelled.
    first, second = (
        await _installation(t),
        await _installation(t, OTHER_INSTALLATION_ID),
    )
    assert [(run.delivery_id, run.installation_id) for run in await _stored(t)] == [
        ("alices-1", first),
        ("alices-2", first),
        ("bobs-1", second),
    ]


async def test_after_a_transfer_and_back_each_side_has_its_own_runs(
    t: TwoTenants,
) -> None:
    await _record(t, "alices-1")
    await _bob_gets_701(t)
    await _record(t, "bobs-1", installation=OTHER_INSTALLATION_ID)

    await _alice_gets_it_back(t)
    await _record(t, "alices-2")

    # Bob's time with the repository is none of Alice's business.
    assert await _seen_by(t, t.alice) == ["alices-2", "alices-1"]
    with pytest.raises(NotFoundError):
        await _seen_by(t, t.bob)


async def test_a_transfer_after_the_check_shows_neither_sides_runs(
    live: TwoTenants,
) -> None:
    await _record(live, "alices-1")
    async with live.world.factory() as session, session.begin():
        grant = await live.world.authorizer().require_repo_access(
            session, live.alice, live.repo_a, Permission.READ
        )
        before = await review_runs.list_runs(session, grant, limit=50)
        assert [run.delivery_id for run in before] == ["alices-1"]

        # The row moves while Alice's request is running (in another
        # transaction, past the handler, which would wait for her), and a
        # run is recorded under the new owner.
        await live.world.execute(
            "UPDATE repositories SET installation_id = (SELECT id FROM "
            "installations WHERE github_installation_id = 5151) WHERE id = :id",
            id=live.repo_a,
        )
        await _record(live, "bobs-1", installation=OTHER_INSTALLATION_ID)

        assert await review_runs.list_runs(session, grant, limit=50) == []


async def test_the_runs_of_a_removed_repository_are_shown_to_nobody(
    t: TwoTenants,
) -> None:
    await _record(t, "alices-1")
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_a, Permission.READ
        )
        # Removed in this very transaction: the grant is still good, and
        # the read finds nothing all the same.
        await session.execute(
            text("UPDATE repositories SET removed_at = now() WHERE id = :id"),
            {"id": t.repo_a},
        )
        assert await review_runs.list_runs(session, grant, limit=50) == []
        await session.execute(
            text("UPDATE repositories SET removed_at = NULL WHERE id = :id"),
            {"id": t.repo_a},
        )

    await _remove(t)

    with pytest.raises(NotFoundError):
        await _seen_by(t, t.alice)
    # Kept, for when the same installation gets it back.
    assert len(await _stored(t)) == 1


async def test_a_grant_from_another_request_shows_nothing(t: TwoTenants) -> None:
    await _record(t, "alices-1")
    async with t.world.factory() as session, session.begin():
        earlier = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_a, Permission.ADMIN
        )

    async with t.world.factory() as session, session.begin():
        with pytest.raises(StaleGrantError):
            await review_runs.list_runs(session, earlier, limit=50)


@pytest.mark.parametrize(
    "ctx",
    [TEST, UserContext(1), 1, None, object()],
    ids=["system", "user", "number", "nothing", "object"],
)
async def test_runs_are_read_with_a_grant_and_nothing_else(ctx: Any) -> None:
    session: Any = None
    with pytest.raises(TypeError, match="a RepoGrant is required"):
        await review_runs.list_runs(session, ctx, limit=50)


async def test_runs_are_not_shown_once_the_access_is_too_old(t: TwoTenants) -> None:
    await _record(t, "alices-1")
    t.world.clock.advance(seconds=MAX_AGE.total_seconds() + 1)

    with pytest.raises(NotFoundError):
        await _seen_by(t, t.alice)


# --- Together with people and events: sessions that really commit ---------------------


@contextmanager
def _watching(engine: AsyncEngine) -> Iterator[list[str]]:
    """Every SQL statement sent while the block runs."""
    seen: list[str] = []

    def note(
        connection: Any, cursor: Any, statement: str, *rest: Any, **more: Any
    ) -> None:
        seen.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", note)


async def test_the_gate_is_one_select_without_a_lock(
    live: TwoTenants, db_engine: AsyncEngine
) -> None:
    given_at = await _give(live)
    await _enable(live)

    with _watching(db_engine) as statements:
        assert await _gate(live, given_at + MOMENT) is ReviewGate.ALLOWED

    # The first one is the test's own: it reads the snapshot to ask with.
    _, statement = statements
    assert statement.startswith("SELECT")
    assert not re.search(r"\bFOR\s+(NO KEY |KEY )?(UPDATE|SHARE)\b", statement)
    assert "advisory" not in statement


async def test_a_withdrawal_does_not_wait_for_an_event_that_is_being_processed(
    live: TwoTenants,
) -> None:
    given_at = await _give(live)
    await _enable(live)
    received_at = given_at + MOMENT
    installation_id = await _installation(live)

    async with live.world.factory() as worker, worker.begin():
        snapshot = await _authorized_now(worker)

        async def ask() -> EventGate | None:
            return await reviews.review_gate_for_event(
                worker,
                TEST,
                github_installation_id=INSTALLATION_ID,
                github_repository_id=REPO_A,
                event=ReceivedEvent(received_at, *snapshot),
                current_version=V1,
            )

        first = await ask()
        assert first is not None and first.gate is ReviewGate.ALLOWED
        # The most an event ever holds: its run is written, not committed.
        await review_runs.record_skipped_run(
            worker,
            TEST,
            repository_id=live.repo_a,
            installation_id=installation_id,
            delivery_id="delivery-a",
            pull_request_number=7,
            status=REVIEWS_OFF,
            event_received_at=received_at,
        )

        # No waiting, and no "try again" (409) either.
        await asyncio.wait_for(_withdraw(live), timeout=10)

        # Committed, so the very next question sees it, in the same
        # transaction: an answer from before is worth nothing now.
        second = await ask()
        assert second is not None and second.gate is ReviewGate.NO_CONSENT


async def test_an_event_does_not_wait_for_a_withdrawal_under_way(
    live: TwoTenants,
) -> None:
    await _give(live)

    async with live.world.factory() as person, person.begin():
        # What withdrawing holds while it runs.
        await person.execute(
            text("SELECT id FROM repositories WHERE id = :id FOR NO KEY UPDATE"),
            {"id": live.repo_a},
        )
        await person.execute(
            text("SELECT id FROM repo_consents WHERE revoked_at IS NULL FOR UPDATE")
        )

        assert await asyncio.wait_for(_record(live, "delivery-a"), timeout=10)


# --- The clean-up of the manual check -------------------------------------------------


async def test_the_synthetic_cleanup_takes_its_runs_along_and_no_others(
    t: TwoTenants,
) -> None:
    await _record(t, "alices-1")
    made_up, *_ = SYNTHETIC_REPOSITORY_IDS
    payload = installation_payload(
        "created",
        at(0),
        (made_up,),
        installation_id=SYNTHETIC_INSTALLATION_ID,
        login=SYNTHETIC_ACCOUNT_LOGIN,
    )
    payload["installation"]["account"]["id"] = SYNTHETIC_ACCOUNT_ID
    await t.world.events().on_installation(
        envelope(
            "installation", "created", at(0), installation_id=SYNTHETIC_INSTALLATION_ID
        ),
        payload,
    )
    await _record(
        t,
        "synthetic-1",
        repository=made_up,
        installation=SYNTHETIC_INSTALLATION_ID,
    )
    assert len(await _stored(t)) == 2

    installations, repositories, _ = await SyntheticRecords(t.world.factory).remove()

    assert (installations, repositories) == (1, 1)
    assert [run.delivery_id for run in await _stored(t)] == ["alices-1"]


# --- How it is built ------------------------------------------------------------------


def _source(relative: str) -> str:
    return (SOURCE_DIR / relative).read_text(encoding="utf-8")


def _function(relative: str, name: str) -> str:
    """The source of one function, without comments."""
    for node in ast.walk(ast.parse(_source(relative))):
        if (
            isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef)
            and node.name == name
        ):
            return ast.unparse(node)
    raise AssertionError(f"{relative}: no function {name}")


def _modules_matching(pattern: str) -> list[str]:
    return sorted(
        path.relative_to(SOURCE_DIR).as_posix()
        for path in SOURCE_DIR.rglob("*.py")
        if re.search(pattern, path.read_text(encoding="utf-8"))
    )


def _names_the_runs(node: ast.AST) -> bool:
    """Does this piece of code mention the model of a run?"""
    return any(
        (isinstance(part, ast.Name) and part.id == "ReviewRun")
        or (isinstance(part, ast.Attribute) and part.attr == "ReviewRun")
        for part in ast.walk(node)
    )


def _texts_naming_the_table(tree: ast.Module) -> list[str]:
    """Every string in the code that contains the table's name, however it
    is written: SQL with or without a schema or quotes, a lookup in the
    metadata. Docstrings are prose and do not count (a string that is a
    statement of its own does nothing)."""
    prose = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "review_runs" in node.value.lower()
        and id(node) not in prose
    ]


def test_a_run_holds_nothing_from_the_repository() -> None:
    columns = {column.name: column for column in ReviewRun.__table__.columns}

    # No title, no branch, no author, no code. The commits are two hashes.
    assert list(columns) == [
        "id",
        "repository_id",
        "installation_id",
        "delivery_id",
        "pull_request_number",
        "status",
        "event_received_at",
        "created_at",
        "authorized_consent_id",
        "authorized_switch_on_number",
        "notice_claimed_at",
        "head_sha",
        "base_sha",
        "started_at",
        "finished_at",
        "end_reason",
        "files_reviewed",
        "files_left_out",
    ]
    assert [name for name, column in columns.items() if column.nullable] == [
        "authorized_consent_id",
        "authorized_switch_on_number",
        "notice_claimed_at",
        "head_sha",
        "base_sha",
        "started_at",
        "finished_at",
        "end_reason",
        "files_reviewed",
        "files_left_out",
    ]


def test_runs_are_read_and_written_in_six_modules() -> None:
    # The model, its export and SIX data-access modules: the runs a user or a
    # job asks for, accepting one, working through one (the next tests), what
    # was found in one, running its tests, and what it did cost. The service that
    # shows them to a user names the model as well, and asks nothing itself.
    # Whoever builds a query of its own could forget whose runs they are.
    assert _modules_matching(r"\bReviewRun\b") == [
        "models/__init__.py",
        "models/review_run.py",
        FINDINGS,
        "repositories/generated_tests.py",
        "repositories/rerun.py",
        RUN_INTAKE,
        RUNS,
        RUN_WORK,
        "repositories/sandbox_executions.py",
        "repositories/skipped_runs.py",
        LEDGER,
        "services/rerun.py",
        "services/run_views.py",
    ]
    # Asking for a review again: about the one run the grant was asked for. Read, and
    # never changed.
    again = _source("repositories/rerun.py")
    assert "runs_of_grant(grant)" in _function("repositories/rerun.py", "hold_place")
    assert not re.search(r"(?<!for_)(update|insert|delete)\(", again)
    # A user gets to what belongs to a run through the one filter only.
    own = "runs_of_grant(grant).where(ReviewRun.id == run_id)"
    assert own in _function(FINDINGS, "_run")
    for name in ("list_findings", "list_tool_calls"):
        assert "_run(grant, run_id)" in _function(FINDINGS, name)
    assert own in _function(LEDGER, "list_calls")
    for name in ("list_tests", "list_attempts"):
        assert own in _function("repositories/generated_tests.py", name)
    assert _source(LEDGER).count("ReviewRun.id") == 3
    # A run is asked about there, never changed.
    assert "update(ReviewRun)" not in _source(FINDINGS)
    # The one read without a grant is the manual check's: it looks at what
    # it caused itself. For the system only, and used by nobody else.
    assert _modules_matching(r"\blist_installation_runs\b") == [
        RUNS,
        "services/synthetic.py",
    ]
    inside = _function(RUNS, "list_installation_runs")
    assert "ctx: SystemContext" in inside and "_require(ctx)" in inside
    assert "ReviewRun.installation_id == installation.id" in inside
    # The budget's question. It gets a yes or a no, never a run.
    assert _modules_matching(r"\bis_run_of\b") == [RUNS, "services/budget_reserve.py"]
    asked = _function(RUNS, "is_run_of")
    assert "-> bool" in asked and "_require(ctx)" in asked
    assert "ReviewRun.installation_id == Repository.installation_id" in asked
    # The two questions before every outside call: also a yes or a no. What they have
    # in common is there once.
    for name in ("may_process_run", "may_run_tests"):
        asked = _function(RUNS, name)
        assert "-> bool" in asked and "_require(ctx)" in asked
        assert "_still_authorized(" in asked
    asked = _function(RUNS, "_still_authorized")
    assert "Repository.installation_id == ReviewRun.installation_id" in asked
    assert "reviews_allowed(current_version, event=event)" in asked
    # Nor does anybody else name the table, in SQL written by hand or in a
    # lookup. (Importing the module is no string, so it does not count.)
    assert [
        module
        for module in _modules_matching(r"(?i)review_runs")
        if not module.startswith("migrations/")
        and _texts_naming_the_table(ast.parse(_source(module)))
    ] == [
        # The foreign keys of what belongs to a run.
        "models/finding.py",
        "models/generated_test.py",
        "models/review_run.py",
        "models/sandbox_execution.py",
        "models/tool_call.py",
    ]
    # Whoever asks for a run does not change it.
    source = _source(RUNS)
    for word in ("update(", "delete(", "do_update"):
        assert word not in source.replace("on_conflict_do_nothing", ""), word


def test_working_through_a_run_is_for_one_service_and_deletes_nothing() -> None:
    source = _source(RUN_WORK)
    assert "RepoGrant" not in source and "require_grant" not in source
    assert "delete(" not in source
    # Every change says from which state: whoever comes second changes nothing.
    changes = source.split("update(ReviewRun)")[1:]
    # The other two: a lock, and the row of the pull request.
    others = source.count(".with_for_update(") + source.count(".on_conflict_do_update(")
    assert len(changes) == source.count("update(") - others == 5
    states = ("ReviewRunStatus.QUEUED", "ReviewRunStatus.RUNNING", ".in_(found)")
    for change in changes:
        where = change[: change.index(".values(")]
        assert any(state in where for state in states)
    assert _modules_matching(r"app\.repositories\.run_processing\b") == [
        "services/publisher.py",
        "services/pull_reader.py",
        "services/reviewer.py",
        "services/run_processing.py",
    ]


def test_accepting_a_run_is_for_the_system_and_changes_only_what_it_says() -> None:
    tree = ast.parse(_source(RUN_INTAKE))

    assert [
        (type(node).__name__, getattr(node, "name", None))
        for node in tree.body
        if _names_the_runs(node)
    ] == [
        ("AsyncFunctionDef", "run_of_delivery"),
        ("AsyncFunctionDef", "add_run"),
        ("AsyncFunctionDef", "supersede_older"),
        ("AsyncFunctionDef", "notice_target"),
        ("AsyncFunctionDef", "claim_notice"),
        # The rule for what counts, as a question: for the quota and for what a user
        # is shown about it.
        ("FunctionDef", "accepted_reviews"),
    ]
    # No grant anywhere. A user gets here only through ``services/rerun.py``, after
    # ``require_repo_access(WRITE)`` and the gate. Only that one, the services of the
    # quota, and what shows a user their own or an administrator each account's, know
    # the module.
    source = _source(RUN_INTAKE)
    assert "RepoGrant" not in source and "require_grant" not in source
    assert _modules_matching(r"app\.repositories\.review_intake\b") == [
        "repositories/admin_reads.py",
        "repositories/own_usage.py",
        "services/quota_notice.py",
        "services/rerun.py",
        "services/review_quota.py",
        "services/run_follow_up.py",
        "services/usage_views.py",
    ]
    # Two changes: the claim, and ending the open runs that are replaced. Nothing
    # is deleted.
    assert source.count("update(ReviewRun)") == source.count("update(") == 2
    ended = _function(RUN_INTAKE, "supersede_older")
    for column in ("repository_id", "installation_id", "pull_request_number"):
        assert f"ReviewRun.{column} == this.{column}" in ended
    claim = _function(RUN_INTAKE, "claim_notice")
    assert ".values(notice_claimed_at=now)" in claim
    assert "ReviewRun.id == target.run_id" in claim
    assert "delete(" not in source
    # After a transfer the comment is not posted in the new owner's name.
    place = _function(RUN_INTAKE, "notice_target")
    assert "Repository.installation_id == run.installation_id" in place
    assert "reviews_allowed(current_version, event=event)" in place


def test_no_other_function_of_the_module_touches_the_runs() -> None:
    # Private or public, async or not, inside a class or at the top: each
    # one that touches the runs is listed here and has a test of whose
    # runs it returns. A new one has to be added, and looked at.
    tree = ast.parse(_source(RUNS))
    touching = [node for node in tree.body if _names_the_runs(node)]

    assert [
        (type(node).__name__, getattr(node, "name", None)) for node in touching
    ] == [
        ("AsyncFunctionDef", "record_skipped_run"),
        ("FunctionDef", "runs_of_grant"),
        ("AsyncFunctionDef", "get_run"),
        ("AsyncFunctionDef", "list_runs"),
        ("AsyncFunctionDef", "list_installation_runs"),
        ("AsyncFunctionDef", "is_run_of"),
        ("AsyncFunctionDef", "may_process_run"),
        ("AsyncFunctionDef", "may_run_tests"),
        ("AsyncFunctionDef", "_still_authorized"),
    ]
    # Under its own name only: no "import ReviewRun as ...", no second way
    # to the model.
    imported = [
        (alias.name, alias.asname)
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
        if "review" in alias.name.lower() or alias.name in {"*", "models", "app"}
    ]
    assert imported == [
        ("ReviewRun", None),
        ("ReviewRunStatus", None),
        # The gate, for ``may_process_run``. Not a way to the model.
        ("reviews_allowed", None),
    ]


@pytest.mark.parametrize(
    "code",
    [
        'text("SELECT * FROM public.review_runs WHERE repository_id = :id")',
        """text('SELECT * FROM "review_runs"')""",
        'text("select 1 from REVIEW_RUNS")',
        'User.metadata.tables["review_runs"]',
        'table("review_runs")',
        'text(f"SELECT * FROM review_runs LIMIT {limit}")',
    ],
)
def test_the_search_for_the_tables_name_finds_it_in_every_spelling(code: str) -> None:
    assert _texts_naming_the_table(ast.parse(f"found = {code}"))


def test_the_search_for_the_tables_name_reads_no_prose_and_no_import() -> None:
    code = (
        '"""About ``review_runs``."""\n'
        "from app.repositories.review_runs import record_skipped_run\n"
    )
    assert _texts_naming_the_table(ast.parse(code)) == []


@pytest.mark.parametrize(
    "code",
    [
        "async def _latest(session, ctx):\n    return select(ReviewRun)",
        "def runs_of(repository_id):\n    return select(ReviewRun)",
        "RUNS = select(ReviewRun)",
        "def runs_of():\n    return select(models.ReviewRun.id)",
    ],
    ids=["private", "not async", "at the top", "through the package"],
)
def test_the_search_for_the_model_finds_every_kind_of_query(code: str) -> None:
    (node,) = ast.parse(code).body
    assert _names_the_runs(node)


def test_the_runs_a_user_sees_are_those_of_the_present_installation() -> None:
    read = _function(RUNS, "runs_of_grant")

    assert "ReviewRun.installation_id == Repository.installation_id" in read
    assert "RepoAccess.repository_id == grant.repository_id" in read
    assert "effective_rows(grant.user_id, grant.fresh_after)" in read
    # Both begin with it, and ask nothing else.
    for name in ("get_run", "list_runs"):
        function = _function(RUNS, name)
        assert "require_grant(session, ctx)" in function
        assert function.count("runs_of_grant(grant)") == 1
        assert function.count("session.execute(") == 1


# --- The migration --------------------------------------------------------------------


async def test_ninth_migration_adds_and_removes_only_the_table_of_runs(
    db_engine: AsyncEngine, db_schema: None
) -> None:
    async def look() -> tuple[set[str], list[tuple[str, ...]]]:
        async with db_engine.connect() as connection:
            tables = await connection.run_sync(
                lambda sync: set(inspect(sync).get_table_names())
            )
            # Everything else the schema consists of, by name.
            others = await connection.execute(
                text(
                    "SELECT 'column', table_name, column_name "
                    "FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name <> 'review_runs' "
                    "UNION ALL SELECT 'index', tablename, indexname FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename <> 'review_runs' "
                    "UNION ALL SELECT 'trigger', '', tgname FROM pg_trigger "
                    "WHERE NOT tgisinternal "
                    "UNION ALL SELECT 'function', '', proname FROM pg_proc "
                    "JOIN pg_namespace n ON n.oid = pronamespace "
                    "WHERE n.nspname = 'public'"
                )
            )
            return tables, sorted(tuple(row) for row in others)

    after = await look()
    await downgrade_test_database(db_engine, "0008")
    try:
        before = await look()
    finally:
        await upgrade_test_database(db_engine)
    again = await look()

    assert after[0] == {"alembic_version", *APP_TABLES}
    assert before[0] == after[0] - {
        "findings",
        "tool_calls",
        "generated_tests",
        "sandbox_executions",
        "pull_requests",
        "review_runs",
        "consent_text_activations",
        *BUDGET_TABLES,
    }
    # Nothing else is touched, on the way down or on the way up. (What 0010
    # adds is the subject of test_consent_activation.py.)
    later = (
        "consent_text_activations",
        "repo_consents_need_current_text",
        "authorized_",
        "switch_on",
        "receipt_is_fixed",
        "agreements_void_until",
        # 0013: test_usage_ledger.py.
        "notice_claimed_at",
        "status_known",
        "a_review_was_authorized",
        "origin_is_fixed",
        # 0014: test_run_processing.py.
        "pull_requests",
        "only_go_forward",
        # 0015: test_findings_store.py.
        "findings",
        "tool_calls",
        # 0016: test_generated_tests_store.py.
        "generated_tests",
        # 0017: test_admin_actions.py.
        "old_value",
        "new_value",
        # 0018: test_sandbox_runs.py.
        "sandbox_executions",
        # 0019: test_repository_visibility.py.
        "visibility_",
        # 0011 and 0012: test_budget_*.py, test_model_prices.py, test_app_settings.py.
        *BUDGET_TABLES,
        *BUDGET_GUARDS,
    )
    assert before[1] == [
        row
        for row in after[1]
        if not any(name in part for part in row for name in later)
    ]
    assert again == after

    async with db_engine.connect() as connection:
        keys, unique, indexes, checks, rows = await connection.run_sync(
            lambda sync: (
                inspect(sync).get_foreign_keys("review_runs"),
                inspect(sync).get_unique_constraints("review_runs"),
                inspect(sync).get_indexes("review_runs"),
                inspect(sync).get_check_constraints("review_runs"),
                sync.execute(text("SELECT count(*) FROM review_runs")).scalar_one(),
            )
        )
    assert rows == 0
    # No key to the deliveries: those rows are deleted after 30 days.
    assert {
        (key["constrained_columns"][0], key["referred_table"]): key["options"]
        for key in keys
    } == {
        ("repository_id", "repositories"): {"ondelete": "CASCADE"},
        ("installation_id", "installations"): {"ondelete": "CASCADE"},
    }
    assert [constraint["column_names"] for constraint in unique] == [["delivery_id"]]
    # What a user asks for, and (0013) what the quota counts. By name: the order
    # in which the database lists them means nothing.
    assert {
        index["name"]: index["column_names"] for index in indexes if not index["unique"]
    } == {
        "ix_review_runs_repository_id_installation_id_id": [
            "repository_id",
            "installation_id",
            "id",
        ],
        "ix_review_runs_installation_id_created_at": ["installation_id", "created_at"],
        "ix_review_runs_repository_id_pull_request_number": [
            "repository_id",
            "pull_request_number",
        ],
        "ix_review_runs_open": ["id"],
    }
    assert {check["name"] for check in checks} == {
        "ck_review_runs_a_review_was_authorized",
        "ck_review_runs_files_counted_together",
        "ck_review_runs_no_review_has_a_reason",
        "ck_review_runs_status_known",
        "ck_review_runs_pull_request_number_positive",
    }


def test_the_migration_writes_no_row_and_reads_no_setting() -> None:
    migration = _source("migrations/versions/0009_review_runs.py")

    assert "INSERT" not in migration.upper()
    assert "bulk_insert" not in migration and "op.execute" not in migration
    assert "get_settings" not in migration and "os.environ" not in migration
    assert "from app" not in migration and "import app" not in migration
