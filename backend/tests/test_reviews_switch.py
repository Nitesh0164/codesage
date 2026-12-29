"""The reviews switch and the one gate "may this repository be reviewed?".

The real service, the real live check, the real data layer and the real
triggers on PostgreSQL. Only GitHub is a stand-in.

The world of ``support.authz.two_tenants``:

    installation 4242: repositories 701, 702     installation 5151: 703
    ALICE: 701 admin, 702 read                   BOB: 703 write

plus CAROL where a second administrator of 701 is needed.

Reviews run only if BOTH hold: an administrator switched them on, and the
repository has a consent that counts for the text that is current today.
Whenever the consent ends, the switch goes off with it, and it stays off
until somebody switches it on again.
"""

import asyncio
import dataclasses
import importlib
import io
import json
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.auth.permissions import Permission
from app.core import consent_text
from app.core.config import Settings
from app.core.errors import (
    ConflictError,
    ConsentRequiredError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.core.logging import configure_logging
from app.github.errors import GitHubAppError, GitHubUnavailableError
from app.main import create_app
from app.models import AuditLog, RepoConsent, Repository
from app.repositories import consents, reviews, tenant
from app.repositories.consents import (
    PROOF_MAX_AGE,
    AdminGrantRequiredError,
    ConsentBusyError,
    StaleProofError,
)
from app.repositories.context import SystemContext, UserContext
from app.repositories.reviews import ReviewGate
from app.services.admin import AdminService
from app.services.consents import ConsentState, RequestRecord
from app.services.sessions import SignedInUser
from support.access import MAX_AGE, StubGitHub, access_rows
from support.accounts import SessionFactory
from support.authz import (
    ALICE_GITHUB_ID,
    ALICE_LOGIN,
    NO_SUCH_ID,
    TwoTenants,
    two_tenants,
)
from support.consent import proof_for, put_text_into_force
from support.database import TEST_DB_SETTINGS, assert_safe_test_database
from support.installations import (
    INSTALLATION_ID,
    OTHER_INSTALLATION_ID,
    REPO_A,
    REPO_B,
    at,
    envelope,
    installation_payload,
    repositories_payload,
)
from support.redis import TEST_REDIS_SETTINGS

TEST = SystemContext("reviews_switch_tests")
CAROL_GITHUB_ID = 53535
V1, V2 = "v1", "v2"
REQUEST = RequestRecord(
    method="DELETE", route="/api/v1/repos/{repo_id}/consent", request_id="request-0001"
)
OUTAGE = GitHubUnavailableError("timeout")
MOMENT = timedelta(microseconds=1)

Hook = Callable[[], Awaitable[None]]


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


def _github(t: TwoTenants, user: SignedInUser | None = None) -> StubGitHub:
    return t.world.github[(user or t.alice).user_id]


def _questions(t: TwoTenants) -> int:
    return sum(stub.finds for stub in t.world.github.values())


async def _carol(t: TwoTenants) -> SignedInUser:
    carol = await t.world.user(CAROL_GITHUB_ID, "carol-login-marker")
    await t.world.sync(carol, i4242={REPO_A: "admin"})
    return carol


async def _give(
    t: TwoTenants, user: SignedInUser | None = None, *, version: str = V1
) -> ConsentState:
    return await t.world.consent(version=version).give(
        user or t.alice, t.repo_a, accepted_version=version
    )


async def _withdraw(t: TwoTenants, user: SignedInUser | None = None) -> ConsentState:
    return await t.world.consent().withdraw(user or t.alice, t.repo_a, request=REQUEST)


async def _enable(
    t: TwoTenants,
    user: SignedInUser | None = None,
    repository_id: int | None = None,
    *,
    version: str = V1,
) -> ConsentState:
    return await t.world.consent(version=version).enable_reviews(
        user or t.alice, repository_id or t.repo_a
    )


async def _disable(
    t: TwoTenants,
    user: SignedInUser | None = None,
    repository_id: int | None = None,
) -> ConsentState:
    return await t.world.consent().disable_reviews(
        user or t.alice, repository_id or t.repo_a
    )


async def _on(t: TwoTenants, *, version: str = V1) -> ConsentState:
    """Alice consents for 701 and switches its reviews on."""
    await _give(t, version=version)
    return await _enable(t, version=version)


async def _state(
    t: TwoTenants, user: SignedInUser | None = None, *, version: str = V1
) -> ConsentState:
    return await t.world.consent(version=version).state_for(user or t.alice, t.repo_a)


async def _gate(
    t: TwoTenants, repository_id: int | None = None, *, version: str = V1
) -> ReviewGate:
    """What a job is told before it touches a pull request."""
    async with t.world.factory() as session, session.begin():
        return await reviews.review_gate_for_repository(
            session, TEST, repository_id or t.repo_a, current_version=version
        )


async def _switch(t: TwoTenants, repository_id: int | None = None) -> bool:
    """The stored switch itself, as the table holds it."""
    async with t.world.factory() as session:
        found = await session.execute(
            select(Repository.reviews_enabled).where(
                Repository.id == (repository_id or t.repo_a)
            )
        )
        return bool(found.scalar_one())


async def _disabled_at(t: TwoTenants) -> datetime | None:
    async with t.world.factory() as session:
        found = await session.execute(
            select(Repository.reviews_disabled_at).where(Repository.id == t.repo_a)
        )
        return found.scalar_one()


async def _open_consents(t: TwoTenants) -> int:
    async with t.world.factory() as session:
        found = await session.execute(
            select(RepoConsent.id).where(RepoConsent.revoked_at.is_(None))
        )
        return len(found.all())


async def _audit(t: TwoTenants) -> list[AuditLog]:
    async with t.world.factory() as session:
        found = await session.execute(select(AuditLog).order_by(AuditLog.id))
        return list(found.scalars())


def _down(
    t: TwoTenants, error: GitHubAppError = OUTAGE, meanwhile: Hook | None = None
) -> None:
    """From now on GitHub fails every admin question about Alice with
    ``error``; ``meanwhile`` happens while the (first) question is out."""
    github = _github(t)
    pending = [meanwhile] if meanwhile is not None else []

    async def failing(*args: Any, **kwargs: Any) -> Any:
        github.finds += 1
        while pending:
            await pending.pop()()
        raise error

    github.find_installation_repository = failing  # type: ignore[method-assign]


def _meanwhile(t: TwoTenants, hook: Hook) -> None:
    """``hook`` happens while GitHub is being asked about Alice the next
    time; GitHub then answers as usual."""
    github = _github(t)
    original = github.find_installation_repository
    pending = [hook]

    async def slow(*args: Any, **kwargs: Any) -> Any:
        answer = await original(*args, **kwargs)
        while pending:
            await pending.pop()()
        return answer

    github.find_installation_repository = slow  # type: ignore[method-assign]


async def _remove_repository(t: TwoTenants, minute: float = 5) -> None:
    await t.world.events().on_installation_repositories(
        envelope("installation_repositories", "removed", at(minute)),
        repositories_payload("removed", at(minute), REPO_A),
    )


async def _transfer(t: TwoTenants, minute: float = 5) -> None:
    await t.world.events().on_installation_repositories(
        envelope(
            "installation_repositories",
            "added",
            at(minute),
            installation_id=OTHER_INSTALLATION_ID,
        ),
        repositories_payload(
            "added", at(minute), REPO_A, installation_id=OTHER_INSTALLATION_ID
        ),
    )


async def _suspend(t: TwoTenants, minute: float = 5) -> None:
    await t.world.events().on_installation(
        envelope("installation", "suspend", at(minute)),
        installation_payload("suspend", at(minute), suspended_at=at(minute)),
    )


async def _unsuspend(t: TwoTenants, minute: float = 6) -> None:
    await t.world.events().on_installation(
        envelope("installation", "unsuspend", at(minute)),
        installation_payload("unsuspend", at(minute)),
    )


async def _uninstall(t: TwoTenants, minute: float = 5) -> None:
    await t.world.events().on_installation(
        envelope("installation", "deleted", at(minute)),
        installation_payload("deleted", at(minute)),
    )


async def _resync(t: TwoTenants) -> None:
    """A second later, a sync finds Alice where she was at the start."""
    t.world.clock.advance(seconds=1)
    await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: "read"})


async def _lifted(t: TwoTenants) -> None:
    """An "unsuspend" (GitHub's minute 10) is received and processed now."""
    t.world.clock.advance(minutes=5)
    await t.world.events().on_installation(
        envelope("installation", "unsuspend", t.world.clock()),
        installation_payload("unsuspend", at(10)),
    )


async def _suspended_before_that(t: TwoTenants) -> None:
    """The "suspend" from before it (GitHub's minute 9) arrives only now."""
    t.world.clock.advance(minutes=5)
    await t.world.events().on_installation(
        envelope("installation", "suspend", t.world.clock()),
        installation_payload("suspend", at(9), suspended_at=at(9)),
    )


async def _late_suspension(t: TwoTenants) -> None:
    """Deliveries overtake each other: the installation is never seen
    suspended, and what was agreed before the lifting ends all the same."""
    await _lifted(t)
    await _suspended_before_that(t)


async def _came_back(t: TwoTenants) -> None:
    """An "added" (GitHub's minute 10) is received and processed now."""
    t.world.clock.advance(minutes=5)
    await t.world.events().on_installation_repositories(
        envelope("installation_repositories", "added", t.world.clock()),
        repositories_payload("added", at(10), REPO_A),
    )


async def _removed_before_that(t: TwoTenants) -> None:
    """The "removed" from before it (GitHub's minute 9) arrives only now."""
    t.world.clock.advance(minutes=5)
    await t.world.events().on_installation_repositories(
        envelope("installation_repositories", "removed", t.world.clock()),
        repositories_payload("removed", at(9), REPO_A),
    )


async def _late_news_of_another_owner(t: TwoTenants) -> None:
    """An "added" of 5151, older than what is stored: it moves nothing."""
    t.world.clock.advance(minutes=5)
    await t.world.events().on_installation_repositories(
        envelope(
            "installation_repositories",
            "added",
            t.world.clock(),
            installation_id=OTHER_INSTALLATION_ID,
        ),
        repositories_payload(
            "added", at(-1), REPO_A, installation_id=OTHER_INSTALLATION_ID
        ),
    )


async def _late_removal(t: TwoTenants) -> None:
    """The same with a removal: the repository is never seen removed."""
    await _came_back(t)
    await _removed_before_that(t)


async def _nothing(t: TwoTenants) -> None:
    return None


_ENDINGS = [
    _remove_repository,
    _transfer,
    _suspend,
    _uninstall,
    _late_suspension,
    _late_removal,
]
_ENDING_IDS = [
    "removed",
    "transferred",
    "suspended",
    "uninstalled",
    "suspended late",
    "removed late",
]


# --- Off by default; on needs both ---------------------------------------------------


async def test_reviews_are_off_until_somebody_consents_and_switches_them_on(
    t: TwoTenants,
) -> None:
    assert await _gate(t) is ReviewGate.NO_CONSENT
    assert (await _state(t)).reviews_enabled is False

    await _give(t)
    # Consent alone switches nothing on.
    assert await _switch(t) is False
    assert await _gate(t) is ReviewGate.SWITCHED_OFF
    assert (await _state(t)).reviews_enabled is False

    state = await _enable(t)

    assert state == ConsentState(
        repository_id=t.repo_a,
        active=True,
        current_text_version=V1,
        granted_at=state.granted_at,
        granted_by_you=True,
        reviews_enabled=True,
        can_change=True,
    )
    assert await _switch(t) is True
    assert await _gate(t) is ReviewGate.ALLOWED
    # Other repositories are not touched.
    assert await _gate(t, t.repo_b) is ReviewGate.NO_CONSENT
    assert await _gate(t, t.repo_c) is ReviewGate.NO_CONSENT
    assert await _gate(t, NO_SUCH_ID) is ReviewGate.NO_CONSENT


async def test_without_consent_the_switch_is_refused_and_github_is_not_asked(
    t: TwoTenants,
) -> None:
    with pytest.raises(ConsentRequiredError) as caught:
        await _enable(t)

    assert caught.value.code == "consent_required"
    assert caught.value.status_code == 409
    assert _questions(t) == 0
    assert await _switch(t) is False


async def test_switching_on_twice_asks_github_once(t: TwoTenants) -> None:
    await _on(t)
    asked = _questions(t)

    again = await _enable(t)

    assert again.reviews_enabled is True
    assert _questions(t) == asked


async def test_a_second_administrator_may_switch(t: TwoTenants) -> None:
    carol = await _carol(t)
    await _give(t)

    state = await _enable(t, carol)

    # On, by Carol, for the consent Alice gave.
    assert (state.reviews_enabled, state.granted_by_you) == (True, False)
    assert (await _disable(t, t.alice)).reviews_enabled is False
    assert await _switch(t) is False


async def test_everybody_who_sees_the_repository_sees_whether_it_is_reviewed(
    t: TwoTenants,
) -> None:
    carol = await _carol(t)
    await _on(t)

    assert (await _state(t, carol)).reviews_enabled is True
    listed = await t.world.repositories().list_for(t.alice, limit=50)
    assert {r.repository_id: r.reviews_enabled for r in listed.repositories} == {
        t.repo_a: True,
        t.repo_b: False,
    }
    assert (
        await t.world.repositories().get_for(t.alice, t.repo_a)
    ).reviews_enabled is True
    # Bob's tenant: his list shows his repository, off, and nothing else.
    theirs = await t.world.repositories().list_for(t.bob, limit=50)
    assert {r.repository_id: r.reviews_enabled for r in theirs.repositories} == {
        t.repo_c: False
    }


async def test_a_list_without_a_text_version_shows_everything_off(
    t: TwoTenants,
) -> None:
    await _on(t)

    async with t.world.factory() as session, session.begin():
        fresh_after = t.world.clock() - MAX_AGE
        without = await tenant.list_repositories(
            session, UserContext(t.alice.user_id), fresh_after=fresh_after, limit=50
        )
        with_v1 = await tenant.list_repositories(
            session,
            UserContext(t.alice.user_id),
            fresh_after=fresh_after,
            limit=50,
            current_version=V1,
        )

    # Not knowing which text is current = no consent counts.
    assert [r.reviews_enabled for r in without] == [False, False]
    assert [r.reviews_enabled for r in with_v1] == [True, False]


async def _admin_list(t: TwoTenants, service: AdminService) -> dict[int, bool]:
    """What an administrator of CodeSage is shown for every repository."""
    admin = await service.authorize(
        t.alice,
        action="admin.repositories.list",
        method="GET",
        route="/api/v1/admin/repositories",
        request_id="request-0002",
    )
    page = await service.repositories(admin, limit=50)
    return {r.repository_id: r.reviews_enabled for r in page.repositories}


@pytest.mark.usefixtures("a_second_text")
async def test_the_administrators_list_shows_the_gates_answer_too(
    t: TwoTenants,
) -> None:
    await _on(t)
    expected = {t.repo_a: True, t.repo_b: False, t.repo_c: False}

    assert await _admin_list(t, t.world.admins(ALICE_GITHUB_ID)) == expected
    # Under a newer text nothing is reviewed, whatever the stored switch
    # says; a service that was not told the current text shows the same.
    assert await _switch(t) is True
    for version in (V2, None):
        service = AdminService(
            t.world.factory,
            admin_github_ids=frozenset({ALICE_GITHUB_ID}),
            text_version=version,
            clock=t.world.clock,
        )
        assert await _admin_list(t, service) == dict.fromkeys(expected, False)


async def test_the_application_tells_both_lists_the_current_text(
    live: TwoTenants, make_settings: Callable[..., Settings]
) -> None:
    await _on(live)
    # The application's services read the real clock, the world's rows
    # are from the test's clock: say that the access was confirmed now.
    await live.world.execute(
        "UPDATE users SET access_synced_at = date_trunc('milliseconds', now())"
    )
    await live.world.execute(
        "UPDATE repo_access SET synced_at = u.access_synced_at "
        "FROM users u WHERE u.id = repo_access.user_id"
    )
    # The application builds its own engine from its settings: they must
    # name the throwaway test database, and that is checked before the
    # first statement.
    app = create_app(
        make_settings(
            **TEST_DB_SETTINGS,
            **TEST_REDIS_SETTINGS,
            consent_text_version=V1,
            admin_github_ids=str(ALICE_GITHUB_ID),
        )
    )

    # The real startup, and the two services exactly as it built them.
    async with app.router.lifespan_context(app):
        assert_safe_test_database(app.state.engine.url)
        listed = await app.state.repository_service.list_for(live.alice, limit=50)
        one = await app.state.repository_service.get_for(live.alice, live.repo_a)
        for_admins = await _admin_list(live, app.state.admin_service)

    assert {r.repository_id: r.reviews_enabled for r in listed.repositories} == {
        live.repo_a: True,
        live.repo_b: False,
    }
    assert one.reviews_enabled is True
    assert for_admins == {live.repo_a: True, live.repo_b: False, live.repo_c: False}


# --- Who may switch -------------------------------------------------------------------


async def test_without_stored_admin_nothing_is_switched_and_github_is_not_asked(
    t: TwoTenants,
) -> None:
    carol = await _carol(t)
    await t.world.consent().give(carol, t.repo_a, accepted_version=V1)
    asked = _questions(t)
    before = await access_rows(t.world.factory)

    for user, repository_id in (
        (t.alice, t.repo_b),  # reads it
        (t.bob, t.repo_c),  # writes it
        (t.bob, t.repo_a),  # another tenant's
        (t.alice, t.repo_c),  # another tenant's
        (t.alice, NO_SUCH_ID),  # does not exist
    ):
        with pytest.raises(NotFoundError):
            await _enable(t, user, repository_id)
        with pytest.raises(NotFoundError):
            await _disable(t, user, repository_id)

    assert _questions(t) == asked
    assert await access_rows(t.world.factory) == before


@pytest.mark.parametrize("role", ["triage", "write", "maintain"])
async def test_every_stored_role_below_admin_is_too_little(
    t: TwoTenants, role: str
) -> None:
    carol = await _carol(t)
    await t.world.consent().give(carol, t.repo_a, accepted_version=V1)
    await t.world.consent().enable_reviews(carol, t.repo_a)
    t.world.clock.advance(seconds=1)
    await t.world.sync(t.alice, i4242={REPO_A: role, REPO_B: "read"})
    _github(t).grant(INSTALLATION_ID, r701="admin")
    asked = _questions(t)

    with pytest.raises(NotFoundError):
        await _disable(t)
    with pytest.raises(NotFoundError):
        await _enable(t)

    assert _questions(t) == asked
    assert await _switch(t) is True
    # She sees that it is reviewed, and that it is not hers to change.
    state = await _state(t)
    assert (state.reviews_enabled, state.can_change) == (True, False)


async def test_githubs_no_beats_the_stored_admin(t: TwoTenants) -> None:
    await _give(t)
    _github(t).grant(INSTALLATION_ID, r701="write")

    with pytest.raises(NotFoundError):
        await _enable(t)

    assert await _switch(t) is False
    # As for consent: the stored row that said too much is gone.
    assert (t.alice.user_id, REPO_A) not in await access_rows(t.world.factory)


async def test_a_role_lowered_while_github_is_asked_is_a_plain_not_found(
    t: TwoTenants,
) -> None:
    await _give(t)

    async def a_sync_lowers_her() -> None:
        t.world.clock.advance(seconds=1)
        await t.world.sync(t.alice, i4242={REPO_A: "write", REPO_B: "read"})

    # GitHub's answer (admin) is already on its way when the sync runs.
    _meanwhile(t, a_sync_lowers_her)
    with pytest.raises(NotFoundError):
        await _enable(t)

    assert await _switch(t) is False


async def test_access_that_is_gone_at_the_write_is_a_plain_not_found(
    t: TwoTenants, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _give(t)

    async def access_gone(*args: Any, **kwargs: Any) -> None:
        return None

    # The data layer's answer "the access no longer holds" (which the lock
    # of the check makes all but impossible) is told as 404, never as
    # "consent required", which would say that the repository exists.
    monkeypatch.setattr(reviews, "enable_reviews", access_gone)
    with pytest.raises(NotFoundError):
        await _enable(t)


async def test_reviews_are_never_switched_on_while_github_cannot_confirm(
    t: TwoTenants,
) -> None:
    await _give(t)
    _down(t, GitHubUnavailableError("rate limited", retry_after_seconds=77))

    with pytest.raises(ServiceUnavailableError) as caught:
        await _enable(t)

    assert caught.value.headers == {"Retry-After": "77"}
    assert await _switch(t) is False
    assert await _audit(t) == []


async def test_switching_off_needs_no_github_and_works_during_an_outage(
    t: TwoTenants,
) -> None:
    await _on(t)
    asked = _questions(t)
    _down(t)

    state = await _disable(t)

    assert (state.reviews_enabled, state.active) == (False, True)
    assert await _gate(t) is ReviewGate.SWITCHED_OFF
    assert _questions(t) == asked
    # A plain switch, not an exception to a rule: nothing for the audit log.
    assert await _audit(t) == []
    # The consent is untouched: switching on again needs no new consent.
    assert await _open_consents(t) == 1


async def test_switching_off_what_is_off_still_records_the_moment(
    t: TwoTenants,
) -> None:
    await _give(t)
    assert await _disabled_at(t) is None

    await _disable(t)
    first = await _disabled_at(t)
    t.world.clock.advance(seconds=5)
    await _disable(t)

    assert first is not None
    assert await _disabled_at(t) == first + timedelta(seconds=5)
    assert await _switch(t) is False


async def test_the_recorded_moment_never_moves_backwards(t: TwoTenants) -> None:
    await _give(t)
    await _disable(t)
    recorded = await _disabled_at(t)
    assert recorded == t.world.clock()

    # A second switching off, written by a process whose clock is behind.
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_a, Permission.ADMIN
        )
        await reviews.disable_reviews(
            session, grant, now=t.world.clock() - timedelta(seconds=30)
        )

    # Otherwise a request verified in those 30 seconds would count again.
    assert await _disabled_at(t) == recorded


async def test_switching_one_repository_leaves_every_other_alone(
    t: TwoTenants,
) -> None:
    # Alice administers 702 as well, and both are reviewed.
    t.world.clock.advance(seconds=1)
    await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: "admin"})
    _github(t).grant(INSTALLATION_ID, r702="admin")
    for repository_id in (t.repo_a, t.repo_b):
        await t.world.consent().give(t.alice, repository_id, accepted_version=V1)
        await _enable(t, repository_id=repository_id)

    await _disable(t)

    assert (await _switch(t), await _switch(t, t.repo_b)) == (False, True)
    assert await _gate(t, t.repo_b) is ReviewGate.ALLOWED
    async with t.world.factory() as session:
        moments = await session.execute(
            select(Repository.id, Repository.reviews_disabled_at)
        )
        recorded = {row.id for row in moments if row.reviews_disabled_at is not None}
    assert recorded == {t.repo_a}

    # And the other way round: on again here changes nothing there.
    t.world.clock.advance(seconds=1)
    await _disable(t, repository_id=t.repo_b)
    t.world.clock.advance(seconds=1)
    await _enable(t)
    assert (await _switch(t), await _switch(t, t.repo_b)) == (True, False)


# --- The consent ends: the reviews go off, and stay off -------------------------------


async def test_withdrawing_the_consent_switches_the_reviews_off_at_once(
    t: TwoTenants,
) -> None:
    await _on(t)

    state = await _withdraw(t)

    assert (state.active, state.reviews_enabled) == (False, False)
    assert await _switch(t) is False
    assert await _gate(t) is ReviewGate.NO_CONSENT


async def test_a_new_consent_does_not_switch_the_reviews_back_on(
    t: TwoTenants,
) -> None:
    await _on(t)
    await _withdraw(t)
    t.world.clock.advance(seconds=1)

    again = await _give(t)

    assert (again.active, again.reviews_enabled) == (True, False)
    assert await _switch(t) is False
    assert await _gate(t) is ReviewGate.SWITCHED_OFF
    # It takes a person, and then it works.
    assert (await _enable(t)).reviews_enabled is True


async def test_a_withdrawal_during_an_outage_switches_off_too(t: TwoTenants) -> None:
    await _on(t)
    _down(t)

    state = await _withdraw(t)

    assert (state.active, state.reviews_enabled) == (False, False)
    assert await _switch(t) is False
    (entry,) = await _audit(t)
    assert entry.action == "consent.withdraw_unverified.github_unavailable"


@pytest.mark.parametrize("ending", _ENDINGS, ids=_ENDING_IDS)
async def test_every_event_that_ends_the_consent_switches_the_reviews_off(
    t: TwoTenants, ending: Any
) -> None:
    await _on(t)

    await ending(t)

    assert await _switch(t) is False
    assert await _open_consents(t) == 0
    assert await _gate(t) is ReviewGate.NO_CONSENT


async def test_lifting_a_suspension_restores_nothing(t: TwoTenants) -> None:
    await _on(t)
    await _suspend(t)

    await _unsuspend(t)
    await _resync(t)

    assert await _switch(t) is False
    assert await _gate(t) is ReviewGate.NO_CONSENT
    # Not by consenting again either: the switch is a decision of its own.
    again = await _give(t)
    assert (again.active, again.reviews_enabled) == (True, False)
    assert await _gate(t) is ReviewGate.SWITCHED_OFF
    assert (await _enable(t)).reviews_enabled is True


async def test_a_suspended_installation_is_never_reviewed(t: TwoTenants) -> None:
    await _on(t)
    # The suspension as the gate alone would see it, with the consent row
    # and the switch still as they were (no event handler ran).
    async with t.world.factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE installations SET suspended_at = now() "
                "WHERE github_installation_id = :id"
            ),
            {"id": INSTALLATION_ID},
        )

    assert await _switch(t) is True
    assert await _gate(t) is ReviewGate.NO_CONSENT


# --- A new consent text ------------------------------------------------------------


@pytest.mark.usefixtures("a_second_text")
async def test_a_new_text_stops_the_reviews_without_any_write(t: TwoTenants) -> None:
    await _on(t)

    # Nothing in the database changed; the setting did.
    assert await _switch(t) is True
    assert await _gate(t, version=V1) is ReviewGate.ALLOWED
    assert await _gate(t, version=V2) is ReviewGate.NO_CONSENT
    state = await _state(t, version=V2)
    assert (state.active, state.reviews_enabled) == (False, False)
    # And the stored switch cannot be used to get around it.
    with pytest.raises(ConsentRequiredError):
        await _enable(t, version=V2)
    assert _questions(t) == 2  # the consent and the first switching on


@pytest.mark.usefixtures("a_second_text")
async def test_accepting_the_new_text_does_not_switch_the_reviews_back_on(
    t: TwoTenants,
) -> None:
    await _on(t)
    t.world.clock.advance(seconds=1)
    await put_text_into_force(t.world.factory, V2)

    accepted = await _give(t, version=V2)

    # A fresh consent AND an explicit switching on, both.
    assert (accepted.active, accepted.reviews_enabled) == (True, False)
    assert await _switch(t) is False
    assert await _gate(t, version=V2) is ReviewGate.SWITCHED_OFF
    t.world.clock.advance(seconds=1)
    assert (await _enable(t, version=V2)).reviews_enabled is True
    assert await _gate(t, version=V2) is ReviewGate.ALLOWED


# --- A request that is older than a decision does not undo it ----------------------


async def _enable_with(t: TwoTenants, proof: Any, *, version: str = V1) -> bool | None:
    """The data layer's switching on, with a proof the test chose."""
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_a, Permission.ADMIN
        )
        return await reviews.enable_reviews(
            session, grant, proof=proof, current_version=version, now=t.world.clock()
        )


async def _asked(t: TwoTenants, ago: timedelta = timedelta(0)) -> Any:
    return await proof_for(t.world.factory, t.alice, t.repo_a, t.world.clock() - ago)


async def test_switching_off_meanwhile_is_not_undone_by_the_request_under_way(
    t: TwoTenants,
) -> None:
    carol = await _carol(t)
    await _give(t)

    async def carol_switches_off() -> None:
        t.world.clock.advance(seconds=1)
        await _disable(t, carol)

    # Alice's request is verified by GitHub; before it is written, Carol
    # switches the reviews off (they were off: it is still a decision).
    _meanwhile(t, carol_switches_off)
    with pytest.raises(ConflictError, match="Try again"):
        await _enable(t)

    assert await _switch(t) is False
    # Asked again, after Carol's decision, it is Alice's decision.
    t.world.clock.advance(seconds=1)
    assert (await _enable(t)).reviews_enabled is True


async def test_the_moment_of_switching_off_is_compared_with_the_question(
    t: TwoTenants,
) -> None:
    await _give(t)
    t.world.clock.advance(seconds=10)
    await _disable(t)
    off_at = t.world.clock()
    t.world.clock.advance(seconds=10)

    # Asked before, and at the very moment of, the switching off: too old.
    for ago in (timedelta(seconds=15), timedelta(seconds=10)):
        with pytest.raises(StaleProofError, match="switched off"):
            await _enable_with(t, await _asked(t, ago))
    assert await _disabled_at(t) == off_at
    assert await _switch(t) is False

    # What was switched off a moment ago somewhere else is not this
    # repository's business.
    async with t.world.factory() as session, session.begin():
        await session.execute(
            text("UPDATE repositories SET reviews_disabled_at = :now WHERE id <> :id"),
            {"now": t.world.clock(), "id": t.repo_a},
        )

    # Asked the smallest moment after it: fine.
    assert await _enable_with(t, await _asked(t, timedelta(seconds=10) - MOMENT))
    assert await _switch(t) is True
    assert await _switch(t, t.repo_b) is False


async def test_a_consent_that_ended_meanwhile_is_not_switched_on(
    t: TwoTenants,
) -> None:
    await _give(t)

    async def withdrawn_and_given_again() -> None:
        t.world.clock.advance(seconds=1)
        await _withdraw(t)
        t.world.clock.advance(seconds=1)
        await _give(t)

    # There IS a consent when the request is written, a newer one. The
    # request was made for the one before.
    _meanwhile(t, withdrawn_and_given_again)
    with pytest.raises(ConflictError, match="Try again"):
        await _enable(t)

    assert await _switch(t) is False
    assert await _gate(t) is ReviewGate.SWITCHED_OFF


async def test_a_consent_that_is_gone_at_the_write_is_not_switched_on(
    t: TwoTenants,
) -> None:
    await _give(t)
    t.world.clock.advance(seconds=30)

    async def ended_by_a_clock_that_is_behind() -> None:
        # The consent ends while GitHub is being asked, stamped by a
        # process whose clock is half a minute behind: by the timestamps
        # alone it ended BEFORE the question. The comparison of times
        # cannot see it. The look at the consent itself does.
        async with t.world.factory() as session, session.begin():
            await session.execute(
                text(
                    "UPDATE repo_consents SET revoked_at = granted_at, "
                    "revoke_reason = 'repository_removed' "
                    "WHERE revoked_at IS NULL"
                )
            )

    _meanwhile(t, ended_by_a_clock_that_is_behind)
    with pytest.raises(ConsentRequiredError):
        await _enable(t)

    assert await _switch(t) is False
    assert await _gate(t) is ReviewGate.NO_CONSENT


async def test_only_this_repositorys_consents_count_and_the_same_instant_counts(
    t: TwoTenants,
) -> None:
    # Alice administers 702 as well; it has a consent that ends later.
    t.world.clock.advance(seconds=1)
    await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: "admin"})
    _github(t).grant(INSTALLATION_ID, r702="admin")
    await _give(t)
    await t.world.consent().give(t.alice, t.repo_b, accepted_version=V1)
    t.world.clock.advance(seconds=10)
    asked_at = t.world.clock()
    proof = await _asked(t)
    t.world.clock.advance(seconds=5)

    # The consent of the OTHER repository is withdrawn after the question.
    await t.world.consent().withdraw(t.alice, t.repo_b, request=REQUEST)
    assert await _enable_with(t, proof) is True
    assert (await _switch(t), await _switch(t, t.repo_b)) == (True, False)

    # This repository's own consent ends at the very instant GitHub was
    # asked (and a new one follows). A tie goes to the ending.
    await _disable(t)
    async with t.world.factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE repo_consents SET revoked_at = :at, "
                "revoke_reason = 'repository_removed' "
                "WHERE revoked_at IS NULL AND repository_id = :id"
            ),
            {"at": asked_at, "id": t.repo_a},
        )
    await _give(t)
    with pytest.raises(StaleProofError, match="a consent ended"):
        await _enable_with(t, proof)
    assert await _switch(t) is False
    # A question asked after both the ending and the switching off: fine.
    t.world.clock.advance(seconds=1)
    assert await _enable_with(t, await _asked(t)) is True


@pytest.mark.usefixtures("a_second_text")
async def test_a_text_accepted_meanwhile_needs_its_own_switching_on(
    t: TwoTenants,
) -> None:
    await _give(t, version=V1)
    t.world.clock.advance(seconds=10)
    asked_before = await _asked(t, timedelta(seconds=5))

    # v2 is accepted now; the proof is from five seconds ago.
    await put_text_into_force(t.world.factory, V2)
    await _give(t, version=V2)

    with pytest.raises(StaleProofError, match="a consent ended"):
        await _enable_with(t, asked_before, version=V2)
    assert await _switch(t) is False
    t.world.clock.advance(seconds=1)
    assert await _enable_with(t, await _asked(t), version=V2) is True


@pytest.mark.parametrize("ending", _ENDINGS, ids=_ENDING_IDS)
async def test_an_event_meanwhile_leaves_the_reviews_off(
    t: TwoTenants, ending: Any
) -> None:
    await _give(t)

    async def happens() -> None:
        await ending(t)

    _meanwhile(t, happens)
    with pytest.raises((NotFoundError, ConflictError, ConsentRequiredError)):
        await _enable(t)

    assert await _switch(t) is False
    assert await _gate(t) is ReviewGate.NO_CONSENT


async def test_the_proof_must_be_this_users_young_and_about_this_place(
    t: TwoTenants,
) -> None:
    carol = await _carol(t)
    await _give(t)
    t.world.clock.advance(minutes=5)
    too_old = await _asked(t, PROOF_MAX_AGE + MOMENT)
    from_the_future = await _asked(t, -MOMENT)
    carols = await proof_for(t.world.factory, carol, t.repo_a, t.world.clock())
    elsewhere = await proof_for(t.world.factory, t.alice, t.repo_b, t.world.clock())

    for proof in (too_old, from_the_future, carols, elsewhere):
        with pytest.raises(StaleProofError):
            await _enable_with(t, proof)
    for not_a_proof in (None, True, object(), "admin"):
        with pytest.raises(TypeError):
            await _enable_with(t, not_a_proof)

    assert await _switch(t) is False
    assert await _enable_with(t, await _asked(t, PROOF_MAX_AGE)) is True


async def test_the_data_layer_wants_a_grant_with_admin(t: TwoTenants) -> None:
    carol = await _carol(t)
    await t.world.consent().give(carol, t.repo_a, accepted_version=V1)
    t.world.clock.advance(seconds=1)
    await t.world.sync(t.alice, i4242={REPO_A: "maintain", REPO_B: "read"})
    proof = await _asked(t)

    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_a, Permission.READ
        )
        with pytest.raises(AdminGrantRequiredError):
            await reviews.enable_reviews(
                session, grant, proof=proof, current_version=V1, now=t.world.clock()
            )
        with pytest.raises(AdminGrantRequiredError):
            await reviews.disable_reviews(session, grant, now=t.world.clock())
        # Reading the gate needs any grant, and a real one.
        assert not await reviews.reviews_allowed_for_grant(
            session, grant, current_version=V1
        )
        with pytest.raises(TypeError):
            await reviews.reviews_allowed_for_grant(
                session,
                UserContext(t.alice.user_id),  # type: ignore[arg-type]
                current_version=V1,
            )
        with pytest.raises(TypeError):
            await reviews.review_gate_for_repository(
                session,
                grant,  # type: ignore[arg-type]
                t.repo_a,
                current_version=V1,
            )

    assert await _switch(t) is False


async def test_the_role_is_read_again_when_the_turn_has_come(t: TwoTenants) -> None:
    await _give(t)
    proof = await _asked(t)

    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_a, Permission.ADMIN
        )
        # Between the check and the write the stored role is lowered.
        # (Another transaction cannot do this while the check's lock is
        # held; the data layer does not rely on that alone.)
        await session.execute(
            text(
                "UPDATE repo_access SET permission = 'maintain' "
                "WHERE user_id = :user AND repository_id = :repository"
            ),
            {"user": t.alice.user_id, "repository": t.repo_a},
        )
        answer = await reviews.enable_reviews(
            session, grant, proof=proof, current_version=V1, now=t.world.clock()
        )

    assert answer is None
    assert await _switch(t) is False


async def test_without_a_consent_the_data_layer_switches_nothing(
    t: TwoTenants,
) -> None:
    assert await _enable_with(t, await _asked(t)) is False
    assert await _switch(t) is False


# --- What is logged ------------------------------------------------------------------


async def test_a_switch_is_logged_with_ids_and_fixed_words(t: TwoTenants) -> None:
    await _give(t)
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    await _enable(t)
    await _enable(t)  # already on: nothing happened, nothing to log
    await _disable(t)
    await _disable(t)  # a decision even if it was off: logged
    with pytest.raises(NotFoundError):
        await _disable(t, t.bob)

    lines = [json.loads(line) for line in buffer.getvalue().splitlines()]
    switches = [
        {k: v for k, v in line.items() if k not in ("timestamp", "level", "logger")}
        for line in lines
        if line["event"] in ("reviews_enabled", "reviews_disabled")
    ]
    ids = {"user_id": t.alice.user_id, "repository_id": t.repo_a}
    assert switches == [
        {"event": "reviews_enabled", **ids},
        {"event": "reviews_disabled", **ids},
        {"event": "reviews_disabled", **ids},
    ]
    logged = buffer.getvalue()
    for secret in (ALICE_LOGIN, "dummy-test-only", "Bearer", "OpenAI"):
        assert secret not in logged, secret


# --- The database's own rules ---------------------------------------------------------


async def _set_switch(t: TwoTenants, repository_id: int, value: bool) -> None:
    async with t.world.factory() as session, session.begin():
        await session.execute(
            text("UPDATE repositories SET reviews_enabled = :value WHERE id = :id"),
            {"value": value, "id": repository_id},
        )


async def test_the_database_refuses_the_switch_without_an_open_consent(
    t: TwoTenants,
) -> None:
    with pytest.raises(IntegrityError, match="reviews need an open consent"):
        await _set_switch(t, t.repo_a, True)

    # With one it takes it; for another repository it still does not.
    await _give(t)
    await _set_switch(t, t.repo_a, True)
    with pytest.raises(IntegrityError, match="reviews need an open consent"):
        await _set_switch(t, t.repo_b, True)
    # Off is always allowed.
    await _set_switch(t, t.repo_a, False)
    await _set_switch(t, t.repo_b, False)

    # A consent that ended is no consent: the row is still there (it is
    # never deleted), and it opens nothing.
    await _withdraw(t)
    with pytest.raises(IntegrityError, match="reviews need an open consent"):
        await _set_switch(t, t.repo_a, True)


async def test_the_database_refuses_a_new_repository_that_is_switched_on(
    t: TwoTenants,
) -> None:
    async with t.world.factory() as session:
        with pytest.raises(IntegrityError, match="reviews need an open consent"):
            await session.execute(
                text(
                    "INSERT INTO repositories (github_repository_id, "
                    "installation_id, full_name, private, reviews_enabled, "
                    "access_github_at, access_received_at) "
                    "SELECT 999001, installation_id, 'a/new', true, true, now(), "
                    "now() FROM repositories WHERE id = :id"
                ),
                {"id": t.repo_a},
            )


async def test_a_consent_under_another_installation_is_no_consent_for_the_switch(
    t: TwoTenants,
) -> None:
    await _on(t)
    # The repository's row is moved by hand, with the switch left on: the
    # database looks at the consent again and finds it belongs elsewhere.
    async with t.world.factory() as session:
        with pytest.raises(IntegrityError, match="reviews need an open consent"):
            await session.execute(
                text(
                    "UPDATE repositories SET installation_id = (SELECT id FROM "
                    "installations WHERE github_installation_id = :other) "
                    "WHERE id = :id"
                ),
                {"other": OTHER_INSTALLATION_ID, "id": t.repo_a},
            )


async def test_the_database_switches_off_when_a_consent_is_revoked_by_hand(
    t: TwoTenants,
) -> None:
    await _on(t)

    # Not through any function of CodeSage: whoever revokes, however.
    async with t.world.factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE repo_consents SET revoked_at = granted_at, "
                "revoke_reason = 'repository_removed' WHERE revoked_at IS NULL"
            )
        )

    assert await _switch(t) is False
    assert await _switch(t, t.repo_b) is False


async def test_the_migration_switches_off_what_had_no_consent(
    t: TwoTenants,
) -> None:
    # What migration 0008 does to a database from before the rule: its
    # statement, run here against a row made the way such a row could
    # have come about (the trigger out of the way for one statement).
    # 701: a consent that ended. 702: an open one. 703: never had one.
    t.world.clock.advance(seconds=1)
    await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: "admin"})
    _github(t).grant(INSTALLATION_ID, r702="admin")
    await _give(t)
    await _withdraw(t)
    await t.world.consent().give(t.alice, t.repo_b, accepted_version=V1)
    async with t.world.factory() as session, session.begin():
        await session.execute(text("ALTER TABLE repositories DISABLE TRIGGER USER"))
        await session.execute(text("UPDATE repositories SET reviews_enabled = true"))
        await session.execute(text("ALTER TABLE repositories ENABLE TRIGGER USER"))
        migration = importlib.import_module(
            "app.migrations.versions.0008_reviews_need_consent"
        )
        await session.execute(text(migration._OFF_WITHOUT_CONSENT))

    # Only the open consent keeps its repository's switch.
    assert await _switch(t, t.repo_a) is False
    assert await _switch(t, t.repo_b) is True
    assert await _switch(t, t.repo_c) is False


# --- At the same moment: sessions that really commit --------------------------------


async def test_switching_on_and_withdrawing_at_once_leaves_no_reviews_without_consent(
    live: TwoTenants,
) -> None:
    for _ in range(6):
        await _give(live)
        results = await asyncio.wait_for(
            asyncio.gather(
                _enable(live),
                _withdraw(live),
                _enable(live),
                return_exceptions=True,
            ),
            timeout=30,
        )

        unexpected = [
            r
            for r in results
            if isinstance(r, BaseException)
            and not isinstance(r, (ConflictError, ConsentRequiredError))
        ]
        assert unexpected == []
        # The withdrawal always wins in the end: no consent, no reviews.
        assert await _open_consents(live) == 0
        assert await _switch(live) is False
        assert await _gate(live) is ReviewGate.NO_CONSENT
        live.world.clock.advance(seconds=2)


async def test_switching_on_and_off_at_once_ends_in_one_of_the_two_and_never_hangs(
    live: TwoTenants,
) -> None:
    carol = await _carol(live)
    await _give(live)

    for _ in range(6):
        results = await asyncio.wait_for(
            asyncio.gather(
                _enable(live),
                _disable(live, carol),
                _enable(live, carol),
                _disable(live),
                return_exceptions=True,
            ),
            timeout=30,
        )
        unexpected = [
            r
            for r in results
            if isinstance(r, BaseException) and not isinstance(r, ConflictError)
        ]
        assert unexpected == []
        # Whatever the order was: the gate and the stored switch agree.
        assert (await _gate(live) is ReviewGate.ALLOWED) == await _switch(live)
        live.world.clock.advance(seconds=2)


@pytest.mark.parametrize("ending", _ENDINGS, ids=_ENDING_IDS)
async def test_an_event_and_a_switching_on_at_once_never_deadlock(
    live: TwoTenants, ending: Any
) -> None:
    await _give(live)

    results = await asyncio.wait_for(
        asyncio.gather(
            _enable(live), ending(live), _enable(live), return_exceptions=True
        ),
        timeout=30,
    )

    unexpected = [
        r
        for r in results
        if isinstance(r, BaseException)
        and not isinstance(r, (ConflictError, ConsentRequiredError, NotFoundError))
    ]
    assert unexpected == []
    # The event is through: its ending stands.
    assert await _open_consents(live) == 0
    assert await _switch(live) is False


@pytest.mark.parametrize("ending", _ENDINGS, ids=_ENDING_IDS)
async def test_an_event_and_a_withdrawal_at_once_never_deadlock(
    live: TwoTenants, ending: Any
) -> None:
    carol = await _carol(live)
    await _on(live)

    results = await asyncio.wait_for(
        asyncio.gather(
            _withdraw(live),
            ending(live),
            _disable(live, carol),
            _withdraw(live, carol),
            return_exceptions=True,
        ),
        timeout=30,
    )

    unexpected = [
        r
        for r in results
        if isinstance(r, BaseException)
        and not isinstance(r, (ConflictError, NotFoundError))
    ]
    assert unexpected == []
    assert await _open_consents(live) == 0
    assert await _switch(live) is False


async def test_while_an_event_holds_the_repository_a_change_is_refused_not_queued(
    live: TwoTenants,
) -> None:
    await _on(live)
    carol = await _carol(live)

    # An installation event in flight, as far as the repository's row.
    async with live.world.factory() as event, event.begin():
        await event.execute(
            text("SELECT id FROM repositories WHERE id = :id FOR UPDATE"),
            {"id": live.repo_a},
        )
        for change in (_disable(live), _withdraw(live, carol)):
            with pytest.raises(ConflictError, match="being changed right now"):
                await asyncio.wait_for(change, timeout=10)

        # The same while GitHub is down: the withdrawal that needs no
        # answer from GitHub does not wait either, and leaves no record
        # of something that did not happen.
        _down(live)
        with pytest.raises(ConflictError, match="being changed right now"):
            await asyncio.wait_for(_withdraw(live), timeout=10)
    assert await _audit(live) == []
    assert await _open_consents(live) == 1

    # The event is through: the same requests go through.
    assert (await _disable(live, carol)).reviews_enabled is False
    assert (await _withdraw(live, carol)).active is False


async def _until_somebody_waits(t: TwoTenants) -> None:
    """Returns when a transaction is waiting for a lock (or fails)."""
    for _ in range(200):
        async with t.world.factory() as session:
            waiting = await session.execute(
                text("SELECT count(*) FROM pg_locks WHERE NOT granted")
            )
            if waiting.scalar_one():
                return
        await asyncio.sleep(0.05)
    raise AssertionError("nobody waited for a lock")


@pytest.mark.parametrize(
    ("before", "ending"),
    [
        (_nothing, _suspend),
        (_nothing, _uninstall),
        # Ends the consent by itself: it proves the suspension.
        (_nothing, _lifted),
        (_nothing, _late_news_of_another_owner),
    ],
    ids=["suspended", "uninstalled", "suspension lifted", "late news elsewhere"],
)
async def test_an_event_waits_for_the_repository_before_it_touches_the_consent(
    live: TwoTenants, before: Any, ending: Any
) -> None:
    """The order that makes a deadlock impossible, held still and looked at.

    A person's request holds the repository's row and is about to end the
    consent (which locks the consent's row). An event that ends the same
    consent must wait for the repository's row BEFORE it locks the
    consent's: otherwise each would hold what the other one needs.
    """
    await _on(live)
    await before(live)
    assert await _open_consents(live) == 1

    async with live.world.factory() as person, person.begin():
        await person.execute(
            text("SELECT id FROM repositories WHERE id = :id FOR NO KEY UPDATE"),
            {"id": live.repo_a},
        )
        event = asyncio.create_task(ending(live))
        try:
            await _until_somebody_waits(live)
            assert not event.done()
            # The event waits, and the consent's row is free: the person's
            # next statement would get it at once.
            await person.execute(
                text(
                    "SELECT id FROM repo_consents WHERE revoked_at IS NULL "
                    "FOR UPDATE NOWAIT"
                )
            )
        except BaseException:
            event.cancel()
            raise

    # The person is through (and changed nothing): the event goes on.
    await asyncio.wait_for(event, timeout=30)
    assert await _open_consents(live) == 0
    assert await _switch(live) is False


async def test_ending_consents_up_to_a_moment_takes_the_same_order_by_itself(
    live: TwoTenants,
) -> None:
    """The data function a late suspension uses, called alone (its one
    caller happens to take the locks just before; it must not depend on
    that)."""
    await _on(live)
    async with live.world.factory() as session:
        found = await session.execute(
            text("SELECT installation_id FROM repositories WHERE id = :id"),
            {"id": live.repo_a},
        )
        installation = int(found.scalar_one())

    async def ends_them() -> int:
        async with live.world.factory() as session, session.begin():
            return await consents.end_consents_given_until(
                session, TEST, installation, live.world.clock(), now=live.world.clock()
            )

    async with live.world.factory() as person, person.begin():
        await person.execute(
            text("SELECT id FROM repositories WHERE id = :id FOR NO KEY UPDATE"),
            {"id": live.repo_a},
        )
        event = asyncio.create_task(ends_them())
        try:
            await _until_somebody_waits(live)
            assert not event.done()
            await person.execute(
                text(
                    "SELECT id FROM repo_consents WHERE revoked_at IS NULL "
                    "FOR UPDATE NOWAIT"
                )
            )
        except BaseException:
            event.cancel()
            raise

    assert await asyncio.wait_for(event, timeout=30) == 1
    assert await _open_consents(live) == 0
    assert await _switch(live) is False


async def test_switching_on_while_an_event_holds_the_repository_says_so(
    live: TwoTenants,
) -> None:
    await _give(live)

    async with live.world.factory() as event, event.begin():
        await event.execute(
            text("SELECT id FROM repositories WHERE id = :id FOR UPDATE"),
            {"id": live.repo_a},
        )
        with pytest.raises(ConflictError, match="being changed right now"):
            await asyncio.wait_for(_enable(live), timeout=10)

    assert await _switch(live) is False
    assert (await _enable(live)).reviews_enabled is True


async def test_the_data_layer_reports_busy_as_its_own_error(live: TwoTenants) -> None:
    await _give(live)
    proof = await _asked(live)

    async with live.world.factory() as event, event.begin():
        await event.execute(
            text(
                "SELECT id FROM installations WHERE github_installation_id = :id "
                "FOR UPDATE"
            ),
            {"id": INSTALLATION_ID},
        )
        with pytest.raises(ConsentBusyError):
            await asyncio.wait_for(_enable_with(live, proof), timeout=10)

    # ... and the same when it holds the repository's row alone (where an
    # event is when it ends the consents).
    async with live.world.factory() as event, event.begin():
        await event.execute(
            text("SELECT id FROM repositories WHERE id = :id FOR UPDATE"),
            {"id": live.repo_a},
        )
        with pytest.raises(ConsentBusyError):
            await asyncio.wait_for(_enable_with(live, proof), timeout=10)
        async with live.world.factory() as session, session.begin():
            grant = await live.world.authorizer().require_repo_access(
                session, live.alice, live.repo_a, Permission.ADMIN
            )
            with pytest.raises(ConsentBusyError):
                await asyncio.wait_for(
                    reviews.disable_reviews(session, grant, now=live.world.clock()),
                    timeout=10,
                )

    assert await _switch(live) is False
    assert await _disabled_at(live) is None
    # Nobody holds anything now: it goes through.
    assert await _enable_with(live, proof) is True
