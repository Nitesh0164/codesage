"""Giving and withdrawing consent, end to end below the HTTP layer.

The real service, the real live check, the real data layer on PostgreSQL.
Only GitHub is a stand-in: per user, a dict of what GitHub would say
about that user, or an error GitHub's client would raise.

The world of ``support.authz.two_tenants``:

    installation 4242: repositories 701, 702     installation 5151: 703
    ALICE: 701 admin, 702 read                   BOB: 703 write

plus CAROL where a second administrator of 701 is needed.

Two things must BOTH say "admin" before a consent changes: what CodeSage
has stored (fresh), and GitHub, asked at that moment. The one exception
is withdrawing while GitHub cannot answer at all.
"""

import asyncio
import dataclasses
import io
import json
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, cast

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.core import consent_text
from app.core.errors import (
    ConflictError,
    ConsentTextMismatchError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.core.logging import configure_logging
from app.github.errors import (
    GitHubAppError,
    GitHubUnavailableError,
    ListingTooLargeError,
    TokenRefreshRefusedError,
    UserRequestRefusedError,
    UserTokenRejectedError,
)
from app.models import AuditLog, RepoConsent
from app.repositories import consents
from app.repositories.consents import PROOF_MAX_AGE, ActiveConsent
from app.repositories.context import SystemContext
from app.services.admin_check import AdminCheck, LiveAdminVerifier, Verdict
from app.services.consents import (
    ConsentService,
    ConsentState,
    RepositoryConsentService,
    RequestRecord,
)
from app.services.sessions import SignedInUser
from app.services.user_tokens import UserTokenService
from support.access import (
    MAX_AGE,
    StubGitHub,
    access_rows,
    set_access_expiry,
    vault,
)
from support.accounts import SessionFactory
from support.authz import (
    ALICE_GITHUB_ID,
    ALICE_LOGIN,
    NO_SUCH_ID,
    TwoTenants,
    two_tenants,
)
from support.consent import put_text_into_force
from support.installations import (
    INSTALLATION_ID,
    REPO_A,
    REPO_B,
    REPO_C,
    at,
    envelope,
    installation_payload,
    repositories_payload,
)
from support.keys import DUMMY_OTHER_KEY

TEST = SystemContext("consent_service_tests")
CAROL_GITHUB_ID = 53535
V1, V2 = "v1", "v2"
ROUTE = "/api/v1/repos/{repo_id}/consent"
REQUEST = RequestRecord(method="DELETE", route=ROUTE, request_id="request-0001")
OUTAGE = GitHubUnavailableError("timeout")
RATE_LIMIT = GitHubUnavailableError("rate limited", retry_after_seconds=77)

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
    """For this test only, a text "v2" is registered next to "v1" (the
    real list holds one text so far). Its words do not matter here: the
    rules are about the version."""
    v1 = consent_text.CONSENT_TEXTS[V1]
    monkeypatch.setattr(
        consent_text,
        "CONSENT_TEXTS",
        {V1: v1, V2: dataclasses.replace(v1, version=V2)},
    )


# --- Helpers ---------------------------------------------------------------------


def _github(t: TwoTenants, user: SignedInUser | None = None) -> StubGitHub:
    """What GitHub says about this user."""
    return t.world.github[(user or t.alice).user_id]


def _questions(t: TwoTenants) -> int:
    """How often GitHub was asked the admin question, by anybody."""
    return sum(stub.finds for stub in t.world.github.values())


async def _carol(t: TwoTenants, **more: str) -> SignedInUser:
    """A second administrator of 701 (``r702="admin"`` adds more)."""
    carol = await t.world.user(CAROL_GITHUB_ID, "carol-login-marker")
    listed = {REPO_A: "admin", **{int(k[1:]): v for k, v in more.items()}}
    await t.world.sync(carol, i4242=listed)
    return carol


async def _give(
    t: TwoTenants,
    user: SignedInUser | None = None,
    repository_id: int | None = None,
    *,
    accepted: str = V1,
    version: str = V1,
    **limits: Any,
) -> ConsentState:
    return await t.world.consent(version=version, **limits).give(
        user or t.alice, repository_id or t.repo_a, accepted_version=accepted
    )


async def _withdraw(
    t: TwoTenants,
    user: SignedInUser | None = None,
    repository_id: int | None = None,
    *,
    request: RequestRecord = REQUEST,
    version: str = V1,
    **limits: Any,
) -> ConsentState:
    return await t.world.consent(version=version, **limits).withdraw(
        user or t.alice, repository_id or t.repo_a, request=request
    )


async def _state(
    t: TwoTenants,
    user: SignedInUser | None = None,
    repository_id: int | None = None,
    *,
    version: str = V1,
) -> ConsentState:
    return await t.world.consent(version=version).state_for(
        user or t.alice, repository_id or t.repo_a
    )


async def _active(
    t: TwoTenants, repository_id: int | None = None, *, version: str = V1
) -> ActiveConsent | None:
    """What a worker would find: the consent that counts, or nothing."""
    async with t.world.factory() as session, session.begin():
        return await consents.active_consent_for_repository(
            session, TEST, repository_id or t.repo_a, current_version=version
        )


async def _rows(t: TwoTenants) -> list[RepoConsent]:
    async with t.world.factory() as session:
        found = await session.execute(select(RepoConsent).order_by(RepoConsent.id))
        return list(found.scalars())


async def _audit(t: TwoTenants) -> list[AuditLog]:
    async with t.world.factory() as session:
        found = await session.execute(select(AuditLog).order_by(AuditLog.id))
        return list(found.scalars())


def _down(
    t: TwoTenants,
    error: GitHubAppError = OUTAGE,
    meanwhile: Hook | None = None,
    user: SignedInUser | None = None,
) -> None:
    """From now on GitHub fails every admin question of this user with
    ``error``; ``meanwhile`` happens while the (first) question is out."""
    github = _github(t, user)
    pending = [meanwhile] if meanwhile is not None else []

    async def failing(*args: Any, **kwargs: Any) -> Any:
        github.finds += 1
        while pending:
            await pending.pop()()
        raise error

    github.find_installation_repository = failing  # type: ignore[method-assign]


async def _remove_repository(t: TwoTenants, minute: float = 5) -> None:
    await t.world.events().on_installation_repositories(
        envelope("installation_repositories", "removed", at(minute)),
        repositories_payload("removed", at(minute), REPO_A),
    )


async def _suspend(t: TwoTenants, minute: float = 5) -> None:
    await t.world.events().on_installation(
        envelope("installation", "suspend", at(minute)),
        installation_payload("suspend", at(minute), suspended_at=at(minute)),
    )


async def _demote(t: TwoTenants, user: SignedInUser | None = None) -> None:
    """A sync, one second later, finds the user with ``write`` on 701."""
    t.world.clock.advance(seconds=1)
    await t.world.sync(user or t.alice, i4242={REPO_A: "write", REPO_B: "read"})


# --- Giving ------------------------------------------------------------------------


async def test_an_administrator_gives_consent(t: TwoTenants) -> None:
    state = await _give(t)

    assert state == ConsentState(
        repository_id=t.repo_a,
        active=True,
        current_text_version=V1,
        granted_at=t.world.clock(),
        granted_by_you=True,
        reviews_enabled=False,
        can_change=True,
    )
    (row,) = await _rows(t)
    assert (
        row.repository_id,
        row.granted_by_user_id,
        row.granted_by_github_user_id,
        row.consent_text_version,
        row.revoked_at,
    ) == (t.repo_a, t.alice.user_id, ALICE_GITHUB_ID, V1, None)
    # GitHub was asked once, about Alice.
    assert (_questions(t), _github(t).finds) == (1, 1)
    # What a worker goes by.
    found = await _active(t)
    assert found is not None and found.consent_id == row.id
    # Giving is not an audited exception: the consent row is the record.
    assert await _audit(t) == []


async def test_giving_twice_keeps_the_first_consent(t: TwoTenants) -> None:
    first = await _give(t)
    t.world.clock.advance(minutes=3)

    second = await _give(t)

    assert second == first
    assert len(await _rows(t)) == 1
    # But GitHub is asked each time: no answer is kept for later.
    assert _questions(t) == 2


async def test_a_second_administrator_finds_the_consent_already_given(
    t: TwoTenants,
) -> None:
    carol = await _carol(t)
    given = await _give(t, t.alice)
    t.world.clock.advance(minutes=1)

    state = await _give(t, carol)

    assert (state.active, state.granted_at, state.granted_by_you) == (
        True,
        given.granted_at,
        False,
    )
    (row,) = await _rows(t)
    assert row.granted_by_user_id == t.alice.user_id


# --- Giving needs the stored permission ---------------------------------------------


async def _cases(t: TwoTenants) -> list[tuple[SignedInUser, int]]:
    return [
        (t.alice, t.repo_b),  # reads it
        (t.bob, t.repo_c),  # writes it
        (t.bob, t.repo_a),  # another tenant's
        (t.alice, t.repo_c),  # another tenant's
        (t.alice, NO_SUCH_ID),  # does not exist
    ]


async def test_without_stored_admin_github_is_not_even_asked(t: TwoTenants) -> None:
    # GitHub would say "admin" to all of them. It is not asked.
    _github(t, t.alice).grant(INSTALLATION_ID, r702="admin")
    _github(t, t.alice).grant(5151, r703="admin")
    _github(t, t.bob).grant(5151, r703="admin")
    _github(t, t.bob).grant(INSTALLATION_ID, r701="admin")
    before = await access_rows(t.world.factory)

    for user, repository_id in await _cases(t):
        with pytest.raises(NotFoundError):
            await _give(t, user, repository_id)
        with pytest.raises(NotFoundError):
            await _withdraw(t, user, repository_id)

    assert _questions(t) == 0
    assert await _rows(t) == []
    assert await access_rows(t.world.factory) == before


async def test_the_answer_without_stored_admin_is_always_the_same(
    t: TwoTenants,
) -> None:
    # Whatever is wrong with the request, and whatever state GitHub is in:
    # somebody who is not a stored administrator learns nothing from it.
    await _give(t)
    _down(t, OUTAGE, user=t.bob)

    for user, repository_id in await _cases(t):
        for accepted in (V1, "v0", ""):
            with pytest.raises(NotFoundError) as caught:
                await _give(t, user, repository_id, accepted=accepted)
            assert caught.value.message == NotFoundError.default_message

    assert _github(t, t.bob).finds == 0


@pytest.mark.parametrize("role", ["triage", "write", "maintain"])
async def test_every_stored_role_below_admin_is_too_little(
    t: TwoTenants, role: str
) -> None:
    carol = await _carol(t, r702="admin")
    await _give(t, carol, t.repo_b)
    # Alice's role on 702 rises to just below admin. GitHub would even
    # say "admin" if it were asked.
    t.world.clock.advance(seconds=1)
    await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: role})
    _github(t, t.alice).grant(INSTALLATION_ID, r702="admin")
    before = await access_rows(t.world.factory)

    with pytest.raises(NotFoundError):
        await _give(t, t.alice, t.repo_b)
    with pytest.raises(NotFoundError):
        await _withdraw(t, t.alice, t.repo_b)

    assert _questions(t) == 1  # Carol's
    assert await _active(t, t.repo_b) is not None
    assert await access_rows(t.world.factory) == before
    # She sees the consent, and that it is not hers to change.
    state = await _state(t, t.alice, t.repo_b)
    assert (state.active, state.can_change) == (True, False)


async def test_stored_access_that_is_too_old_is_no_access(t: TwoTenants) -> None:
    await _give(t)
    t.world.clock.advance(seconds=MAX_AGE.total_seconds() + 1)
    _down(t, OUTAGE)

    # Not for giving, and not for the withdrawal during an outage either:
    # its only basis is a FRESH stored permission.
    with pytest.raises(NotFoundError):
        await _give(t)
    with pytest.raises(NotFoundError):
        await _withdraw(t)

    assert _questions(t) == 1  # the one from the consent above
    (row,) = await _rows(t)
    assert row.revoked_at is None
    assert await _audit(t) == []


# --- Giving needs GitHub's yes ------------------------------------------------------


def _write_only(t: TwoTenants) -> None:
    _github(t).installations[INSTALLATION_ID][REPO_A] = "write"


def _not_listed(t: TwoTenants) -> None:
    del _github(t).installations[INSTALLATION_ID][REPO_A]


def _installation_gone(t: TwoTenants) -> None:
    del _github(t).installations[INSTALLATION_ID]


def _forbidden(t: TwoTenants) -> None:
    _github(t).fail_find = [UserRequestRefusedError(403)]


def _token_rejected(t: TwoTenants) -> None:
    _github(t).fail_find = [UserTokenRejectedError()]


_GITHUB_SAYS_NO = [
    _write_only,
    _not_listed,
    _installation_gone,
    _forbidden,
    _token_rejected,
]
_NO_IDS = ["write only", "not listed", "installation gone", "403", "401"]


@pytest.mark.parametrize("says_no", _GITHUB_SAYS_NO, ids=_NO_IDS)
async def test_githubs_no_beats_the_stored_admin(t: TwoTenants, says_no: Any) -> None:
    # Stored: admin, synced a moment ago. On GitHub: not any more.
    says_no(t)

    with pytest.raises(NotFoundError) as caught:
        await _give(t)

    # The same answer as for a repository that does not exist.
    assert caught.value.message == NotFoundError.default_message
    assert await _rows(t) == []
    assert await _active(t) is None
    # And the stored row GitHub contradicted is gone.
    assert (t.alice.user_id, REPO_A) not in await access_rows(t.world.factory)
    assert (t.alice.user_id, REPO_B) in await access_rows(t.world.factory)


@pytest.mark.parametrize(
    ("error", "retry_after"),
    [
        (GitHubUnavailableError("timeout"), None),
        (GitHubUnavailableError("network error"), None),
        (GitHubUnavailableError("HTTP 503"), None),
        (GitHubUnavailableError("incomplete listing"), None),
        (GitHubUnavailableError("rate limited", retry_after_seconds=77), "77"),
        (GitHubUnavailableError("rate limited", retry_after_seconds=0), "1"),
        (GitHubUnavailableError("rate limited", retry_after_seconds=99_999), "3600"),
        (GitHubUnavailableError("rate limited"), None),
        (ListingTooLargeError(), None),
    ],
    ids=[
        "timeout",
        "network",
        "503",
        "incomplete",
        "rate limit",
        "rate limit 0",
        "rate limit huge",
        "rate limit unknown",
        "listing too large",
    ],
)
async def test_consent_is_never_given_while_github_cannot_confirm(
    t: TwoTenants, error: GitHubAppError, retry_after: str | None
) -> None:
    """THE difference to withdrawing: no fallback. Stored admin, however
    fresh, does not give consent."""
    before = await access_rows(t.world.factory)
    _down(t, error)

    with pytest.raises(ServiceUnavailableError) as caught:
        await _give(t)

    assert "GitHub could not confirm your permission" in caught.value.message
    assert caught.value.headers.get("Retry-After") == retry_after
    assert await _rows(t) == []
    assert await _active(t) is None
    assert await _audit(t) == []
    # Nothing is known, so nothing was corrected.
    assert await access_rows(t.world.factory) == before


async def test_giving_works_again_when_github_is_back(t: TwoTenants) -> None:
    _github(t).fail_find = [OUTAGE]
    with pytest.raises(ServiceUnavailableError):
        await _give(t)

    assert (await _give(t)).active is True


async def test_without_sign_in_settings_nobody_can_be_verified(t: TwoTenants) -> None:
    await _give(t)
    unconfigured = RepositoryConsentService(
        t.world.factory,
        texts=ConsentService(text_version=V1),
        max_age=MAX_AGE,
        verifier=None,
        clock=t.world.clock,
    )

    with pytest.raises(ServiceUnavailableError, match="not configured"):
        await unconfigured.give(t.alice, t.repo_a, accepted_version=V1)
    with pytest.raises(ServiceUnavailableError, match="not configured"):
        await unconfigured.withdraw(t.alice, t.repo_a, request=REQUEST)

    # Not even the withdrawal: "not configured" is not "GitHub is down".
    assert await _active(t) is not None
    assert await _audit(t) == []
    # Reading the state needs no GitHub.
    assert (await unconfigured.state_for(t.alice, t.repo_a)).active is True


# --- When the data layer says no ------------------------------------------------------


async def test_an_installation_event_in_flight_makes_giving_wait_its_turn(
    live: TwoTenants,
) -> None:
    # An event of GitHub is being processed: it holds the installation's
    # row. A consent recorded now could be for a repository that is just
    # being taken away.
    async with live.world.factory() as session, session.begin():
        await session.execute(
            text(
                "SELECT 1 FROM installations WHERE github_installation_id = :id "
                "FOR UPDATE"
            ),
            {"id": INSTALLATION_ID},
        )

        with pytest.raises(ConflictError) as caught:
            await asyncio.wait_for(_give(live), timeout=10)

    # Refused at once (no waiting behind the event), with "try again".
    assert "being changed right now" in caught.value.message
    assert await _rows(live) == []
    # A moment later it goes through.
    assert (await _give(live)).active is True


async def test_access_that_ended_between_the_check_and_the_write_gives_nothing(
    t: TwoTenants, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The data layer looks at the access once more, under its locks, and
    answers "nothing" if it no longer holds. The service turns that into
    "not found", like every other refusal."""

    async def nothing(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(consents, "record_consent", nothing)
    with pytest.raises(NotFoundError):
        await _give(t)
    monkeypatch.undo()

    monkeypatch.setattr(consents, "consent_target", nothing)
    with pytest.raises(NotFoundError):
        await _give(t)
    with pytest.raises(NotFoundError):
        await _withdraw(t)
    monkeypatch.undo()

    assert await _rows(t) == []
    # Refused before GitHub was asked in the second case, after in the
    # first: one question in all.
    assert _questions(t) == 1


# --- The version --------------------------------------------------------------------


@pytest.mark.parametrize(
    "accepted",
    ["v2", "v0", "V1", "v1 ", " v1", "v1\n", "v01", "1", "", "v1.0", "latest"],
)
async def test_only_exactly_the_current_version_can_be_accepted(
    t: TwoTenants, accepted: str
) -> None:
    with pytest.raises(ConsentTextMismatchError) as caught:
        await _give(t, accepted=accepted)

    assert (caught.value.status_code, caught.value.code) == (
        409,
        "consent_text_mismatch",
    )
    # Refused before GitHub is asked, and nothing is written.
    assert _questions(t) == 0
    assert await _rows(t) == []


async def test_the_text_that_was_current_yesterday_cannot_be_accepted_today(
    t: TwoTenants, a_second_text: None
) -> None:
    # The page was open since before the text changed.
    await put_text_into_force(t.world.factory, V2)
    with pytest.raises(ConsentTextMismatchError):
        await _give(t, accepted=V1, version=V2)
    assert await _rows(t) == []

    state = await _give(t, accepted=V2, version=V2)

    assert (state.active, state.current_text_version) == (True, V2)
    (row,) = await _rows(t)
    assert row.consent_text_version == V2


async def test_a_new_text_needs_consent_again(
    t: TwoTenants, a_second_text: None
) -> None:
    await _give(t, accepted=V1, version=V1)
    t.world.clock.advance(minutes=1)

    # The operator moved to v2: what was given for v1 does not count.
    await put_text_into_force(t.world.factory, V2)
    state = await _state(t, version=V2)
    assert (state.active, state.granted_at, state.current_text_version) == (
        False,
        None,
        V2,
    )
    assert await _active(t, version=V2) is None

    renewed = await _give(t, accepted=V2, version=V2)

    assert (renewed.active, renewed.granted_at) == (True, t.world.clock())
    assert [(r.consent_text_version, r.revoke_reason) for r in await _rows(t)] == [
        (V1, "superseded"),
        (V2, None),
    ]


async def test_a_consent_for_an_old_text_can_still_be_withdrawn(
    t: TwoTenants, a_second_text: None
) -> None:
    await _give(t, accepted=V1, version=V1)

    state = await _withdraw(t, version=V2)

    assert state.active is False
    (row,) = await _rows(t)
    assert (row.revoke_reason, row.revoked_by_user_id) == ("user", t.alice.user_id)


# --- Withdrawing -------------------------------------------------------------------


async def test_an_administrator_withdraws_consent(t: TwoTenants) -> None:
    await _give(t)
    t.world.clock.advance(minutes=2)

    state = await _withdraw(t)

    assert state == ConsentState(
        repository_id=t.repo_a,
        active=False,
        current_text_version=V1,
        granted_at=None,
        granted_by_you=False,
        reviews_enabled=False,
        can_change=True,
    )
    (row,) = await _rows(t)
    assert (row.revoked_at, row.revoke_reason, row.revoked_by_user_id) == (
        t.world.clock(),
        "user",
        t.alice.user_id,
    )
    # From this moment a worker finds nothing.
    assert await _active(t) is None
    assert _questions(t) == 2
    # GitHub confirmed it: the ordinary case, not in the audit log.
    assert await _audit(t) == []


async def test_any_administrator_may_withdraw_what_another_gave(t: TwoTenants) -> None:
    carol = await _carol(t)
    await _give(t, t.alice)

    state = await _withdraw(t, carol)

    assert state.active is False
    (row,) = await _rows(t)
    assert (row.granted_by_user_id, row.revoked_by_user_id) == (
        t.alice.user_id,
        carol.user_id,
    )


async def test_withdrawing_what_is_not_there_asks_nobody(t: TwoTenants) -> None:
    _down(t, OUTAGE)

    state = await _withdraw(t)

    assert state.active is False
    assert _questions(t) == 0
    assert await _rows(t) == []
    assert await _audit(t) == []


async def test_withdrawing_twice_ends_it_once(t: TwoTenants) -> None:
    await _give(t)
    first = await _withdraw(t)
    t.world.clock.advance(minutes=1)

    second = await _withdraw(t)

    assert first == second
    (row,) = await _rows(t)
    assert row.revoked_at == t.world.clock() - timedelta(minutes=1)
    # The second time there was nothing to ask GitHub about.
    assert _questions(t) == 2


async def test_withdrawal_needs_githubs_yes_while_github_answers(
    t: TwoTenants,
) -> None:
    await _give(t)
    carol = await _carol(t)
    _github(t, carol).installations[INSTALLATION_ID][REPO_A] = "maintain"

    # Stored: admin. GitHub, asked now: maintain.
    with pytest.raises(NotFoundError):
        await _withdraw(t, carol)

    assert await _active(t) is not None
    assert await _audit(t) == []


# --- Withdrawing while GitHub cannot answer -----------------------------------------


@pytest.mark.parametrize(
    ("error", "action"),
    [
        (
            GitHubUnavailableError("timeout"),
            "consent.withdraw_unverified.github_unavailable",
        ),
        (
            GitHubUnavailableError("network error"),
            "consent.withdraw_unverified.github_unavailable",
        ),
        (
            GitHubUnavailableError("HTTP 502"),
            "consent.withdraw_unverified.github_unavailable",
        ),
        (
            GitHubUnavailableError("incomplete listing"),
            "consent.withdraw_unverified.github_unavailable",
        ),
        (
            GitHubUnavailableError("rate limited", retry_after_seconds=77),
            "consent.withdraw_unverified.github_rate_limited",
        ),
        (
            GitHubUnavailableError("rate limited"),
            "consent.withdraw_unverified.github_rate_limited",
        ),
    ],
    ids=["timeout", "network", "502", "incomplete", "rate limit", "rate limit ?"],
)
async def test_during_an_outage_a_stored_administrator_can_still_withdraw(
    t: TwoTenants, error: GitHubUnavailableError, action: str
) -> None:
    """Switching the sending of code OFF must not depend on GitHub being
    up. It rests on the stored permission alone, and says so on record."""
    await _give(t)
    t.world.clock.advance(minutes=2)
    _down(t, error)

    state = await _withdraw(t, request=RequestRecord("DELETE", ROUTE, "request-4711"))

    assert state.active is False
    (row,) = await _rows(t)
    assert (row.revoked_at, row.revoke_reason, row.revoked_by_user_id) == (
        t.world.clock(),
        "user",
        t.alice.user_id,
    )
    assert await _active(t) is None
    # Exactly one audit row: who, what, why unverified, where, when.
    (entry,) = await _audit(t)
    assert (
        entry.actor_user_id,
        entry.actor_github_user_id,
        entry.action,
        entry.method,
        entry.route,
        entry.target_type,
        entry.target_id,
        entry.request_id,
        entry.occurred_at,
    ) == (
        t.alice.user_id,
        ALICE_GITHUB_ID,
        action,
        "DELETE",
        ROUTE,
        "repository",
        t.repo_a,
        "request-4711",
        t.world.clock(),
    )


async def test_an_outage_does_not_help_whoever_is_no_stored_administrator(
    t: TwoTenants,
) -> None:
    t.world.clock.advance(seconds=1)
    await t.world.sync(t.bob, i5151={REPO_C: "admin"})
    await _give(t, t.alice)
    _down(t, OUTAGE, user=t.bob)

    # Bob administers 703. For 701 he is nobody, outage or not.
    with pytest.raises(NotFoundError):
        await _withdraw(t, t.bob, t.repo_a)

    assert _github(t, t.bob).finds == 0
    assert await _active(t) is not None
    assert await _audit(t) == []


@pytest.mark.parametrize("says_no", _GITHUB_SAYS_NO, ids=_NO_IDS)
async def test_there_is_no_fallback_after_githubs_no(
    t: TwoTenants, says_no: Any
) -> None:
    await _give(t)
    says_no(t)

    with pytest.raises(NotFoundError):
        await _withdraw(t)

    (row,) = await _rows(t)
    assert row.revoked_at is None
    assert await _active(t) is not None
    assert await _audit(t) == []


@pytest.mark.parametrize("says_no", _GITHUB_SAYS_NO, ids=_NO_IDS)
async def test_a_no_followed_by_an_outage_is_still_a_no(
    t: TwoTenants, says_no: Any
) -> None:
    """The attack on the fallback: lose admin on GitHub, get refused, then
    try again in a moment when GitHub does not answer. The refusal took
    the stored admin row away, so there is nothing to fall back on."""
    await _give(t)
    says_no(t)
    with pytest.raises(NotFoundError):
        await _withdraw(t)
    asked = _questions(t)

    _down(t, OUTAGE)
    t.world.clock.advance(seconds=1)
    with pytest.raises(NotFoundError):
        await _withdraw(t)
    with pytest.raises(NotFoundError):
        await _give(t)

    # Refused on the stored permission: GitHub was not asked again.
    assert _questions(t) == asked
    assert await _active(t) is not None
    assert await _audit(t) == []


class _Says:
    """Stands in for the live check: always the same answer, and unlike
    the real one it does NOT delete the stored row after a no."""

    def __init__(self, check: AdminCheck) -> None:
        self.check = check
        self.asked = 0

    async def verify(self, *args: Any) -> AdminCheck:
        self.asked += 1
        return self.check


@pytest.mark.parametrize(
    "reason",
    ["not_admin", "not_listed", "installation_refused", "token_rejected", "no_token"],
)
async def test_a_no_is_a_no_even_while_the_stored_row_still_says_admin(
    t: TwoTenants, reason: str
) -> None:
    # The real check deletes the stored row after GitHub's no, so the
    # second look at the stored permission fails too. The service does
    # not lean on that: the no alone decides.
    await _give(t)
    says_no = _Says(AdminCheck(Verdict.DENIED, reason))
    service = RepositoryConsentService(
        t.world.factory,
        texts=ConsentService(text_version=V1),
        max_age=MAX_AGE,
        verifier=cast(LiveAdminVerifier, says_no),
        clock=t.world.clock,
    )

    with pytest.raises(NotFoundError):
        await service.withdraw(t.alice, t.repo_a, request=REQUEST)
    with pytest.raises(NotFoundError):
        await service.give(t.alice, t.repo_a, accepted_version=V1)

    assert says_no.asked == 2
    assert (t.alice.user_id, REPO_A) in await access_rows(t.world.factory)
    assert await _active(t) is not None
    assert await _audit(t) == []


async def test_there_is_no_fallback_when_the_listing_is_too_large(
    t: TwoTenants,
) -> None:
    await _give(t)
    _down(t, ListingTooLargeError())

    with pytest.raises(ServiceUnavailableError):
        await _withdraw(t)

    assert await _active(t) is not None
    assert await _audit(t) == []


async def test_there_is_no_fallback_when_the_stored_token_cannot_be_read(
    t: TwoTenants,
) -> None:
    await _give(t)
    service = RepositoryConsentService(
        t.world.factory,
        texts=ConsentService(text_version=V1),
        max_age=MAX_AGE,
        verifier=LiveAdminVerifier(
            t.world.factory,
            UserTokenService(
                t.world.factory,
                vault(DUMMY_OTHER_KEY),
                t.world.oauth,  # type: ignore[arg-type]
                t.world.clock,
            ),
            t.world.live_github(),  # type: ignore[arg-type]
            max_requests=10,
            clock=t.world.clock,
        ),
        clock=t.world.clock,
    )

    with pytest.raises(ServiceUnavailableError):
        await service.withdraw(t.alice, t.repo_a, request=REQUEST)

    assert await _active(t) is not None
    assert await _audit(t) == []


async def test_there_is_no_fallback_when_the_token_refresh_is_refused(
    t: TwoTenants,
) -> None:
    await _give(t)
    await set_access_expiry(t.world.factory, t.alice.user_id, t.world.clock())
    t.world.oauth.fail = TokenRefreshRefusedError(
        "incorrect_client_credentials", token_is_dead=False
    )

    with pytest.raises(ServiceUnavailableError):
        await _withdraw(t)

    assert await _active(t) is not None
    assert await _audit(t) == []


async def test_an_outage_of_the_token_endpoint_is_an_outage(t: TwoTenants) -> None:
    await _give(t)
    await set_access_expiry(t.world.factory, t.alice.user_id, t.world.clock())
    t.world.oauth.fail = GitHubUnavailableError("timeout")

    state = await _withdraw(t)

    assert state.active is False
    (entry,) = await _audit(t)
    assert entry.action == "consent.withdraw_unverified.github_unavailable"


async def test_the_fallback_checks_the_stored_permission_again_after_the_outage(
    t: TwoTenants,
) -> None:
    await _give(t)

    async def a_sync_demotes_alice() -> None:
        await _demote(t)

    _down(t, OUTAGE, meanwhile=a_sync_demotes_alice)

    # When the question went out she was a stored administrator. When it
    # came back unanswered, she was not.
    with pytest.raises(NotFoundError):
        await _withdraw(t)

    assert await _active(t) is not None
    assert await _audit(t) == []


async def test_a_withdrawal_that_cannot_be_recorded_does_not_happen(
    t: TwoTenants,
) -> None:
    await _give(t)
    _down(t, OUTAGE)

    # The audit log cannot hold this request id: the record fails.
    with pytest.raises(DBAPIError):
        await _withdraw(t, request=RequestRecord("DELETE", ROUTE, "x" * 65))

    (row,) = await _rows(t)
    assert row.revoked_at is None
    assert await _active(t) is not None
    assert await _audit(t) == []
    # With a record that can be written, it goes through.
    assert (await _withdraw(t)).active is False
    assert len(await _audit(t)) == 1


async def test_the_fallback_is_for_one_repository_only(t: TwoTenants) -> None:
    carol = await _carol(t, r702="admin")
    await _give(t, carol, t.repo_a)
    await _give(t, carol, t.repo_b)
    _down(t, OUTAGE, user=carol)

    await _withdraw(t, carol, t.repo_a)

    assert await _active(t, t.repo_a) is None
    assert await _active(t, t.repo_b) is not None
    (entry,) = await _audit(t)
    assert entry.target_id == t.repo_a


# --- Reading the state ----------------------------------------------------------------


async def test_everybody_who_may_see_the_repository_may_read_its_state(
    t: TwoTenants,
) -> None:
    carol = await _carol(t, r702="admin")
    assert await _state(t, t.alice, t.repo_b) == ConsentState(
        repository_id=t.repo_b,
        active=False,
        current_text_version=V1,
        granted_at=None,
        granted_by_you=False,
        reviews_enabled=False,
        can_change=False,
    )

    given = await _give(t, carol, t.repo_b)

    # Alice only reads 702: she sees that there is consent and since
    # when, that it is not hers, and that she cannot change it.
    assert await _state(t, t.alice, t.repo_b) == ConsentState(
        repository_id=t.repo_b,
        active=True,
        current_text_version=V1,
        granted_at=given.granted_at,
        granted_by_you=False,
        reviews_enabled=False,
        can_change=False,
    )
    assert (await _state(t, carol, t.repo_b)).granted_by_you is True
    # Reading never asks GitHub.
    assert _questions(t) == 1


async def test_the_state_of_a_repository_one_cannot_see_does_not_exist(
    t: TwoTenants,
) -> None:
    await _give(t)

    for user, repository_id in [
        (t.bob, t.repo_a),
        (t.bob, t.repo_b),
        (t.alice, t.repo_c),
        (t.alice, NO_SUCH_ID),
    ]:
        with pytest.raises(NotFoundError):
            await _state(t, user, repository_id)


def test_the_state_names_nobody() -> None:
    # Who gave the consent is not told, only whether it was you.
    assert [f.name for f in dataclasses.fields(ConsentState)] == [
        "repository_id",
        "active",
        "current_text_version",
        "granted_at",
        "granted_by_you",
        "reviews_enabled",
        "can_change",
    ]


# --- While GitHub is being asked ---------------------------------------------------


async def test_a_repository_removed_meanwhile_gets_no_consent(t: TwoTenants) -> None:
    async def removed() -> None:
        await _remove_repository(t)

    _github(t).during_find = removed

    # GitHub still said "admin": its answer was on the way.
    with pytest.raises(NotFoundError):
        await _give(t)

    assert await _rows(t) == []


async def test_a_suspension_meanwhile_gets_no_consent(t: TwoTenants) -> None:
    async def suspended() -> None:
        await _suspend(t)

    _github(t).during_find = suspended

    with pytest.raises(NotFoundError):
        await _give(t)

    assert await _rows(t) == []


async def test_a_demotion_meanwhile_gets_no_consent(t: TwoTenants) -> None:
    async def demoted() -> None:
        await _demote(t)

    _github(t).during_find = demoted

    with pytest.raises(NotFoundError):
        await _give(t)

    assert await _rows(t) == []


async def test_a_withdrawal_meanwhile_is_not_undone_by_the_request_under_way(
    t: TwoTenants,
) -> None:
    """Alice's page still shows "enable". She clicks it while Carol
    withdraws. Alice's request was verified BEFORE Carol's withdrawal: if
    it were written now, the consent would be back a moment after an
    administrator switched it off."""
    carol = await _carol(t)
    await _give(t, t.alice)
    t.world.clock.advance(seconds=30)

    async def carol_withdraws() -> None:
        t.world.clock.advance(seconds=2)
        await _withdraw(t, carol)
        t.world.clock.advance(seconds=2)

    _github(t).during_find = carol_withdraws

    with pytest.raises(ConflictError) as caught:
        await _give(t, t.alice)

    assert caught.value.code == "conflict"
    assert "Try again" in caught.value.message
    (row,) = await _rows(t)
    assert (row.revoke_reason, row.revoked_by_user_id) == ("user", carol.user_id)
    assert await _active(t) is None
    # Trying again asks GitHub again, after the withdrawal: a new decision.
    assert (await _give(t, t.alice)).active is True


async def test_an_ending_by_github_meanwhile_is_not_undone_either(
    t: TwoTenants,
) -> None:
    await _give(t)
    t.world.clock.advance(seconds=30)

    async def removed_and_added_again() -> None:
        await _remove_repository(t, minute=5)
        await t.world.events().on_installation_repositories(
            envelope("installation_repositories", "added", at(6)),
            repositories_payload("added", at(6), REPO_A),
        )
        t.world.clock.advance(seconds=1)
        await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: "read"})

    _github(t).during_find = removed_and_added_again

    # The repository is back and Alice is its administrator again. But
    # GitHub's answer is from before the removal.
    with pytest.raises(ConflictError):
        await _give(t)

    (row,) = await _rows(t)
    assert row.revoke_reason == "repository_removed"
    assert await _active(t) is None


async def test_an_answer_that_took_too_long_is_not_used(t: TwoTenants) -> None:
    await _give(t)

    async def github_takes_its_time() -> None:
        t.world.clock.advance(seconds=PROOF_MAX_AGE.total_seconds() + 1)

    _github(t).during_find = github_takes_its_time
    with pytest.raises(ConflictError):
        await _withdraw(t)
    assert await _active(t) is not None

    await _withdraw(t)
    _github(t).during_find = github_takes_its_time
    with pytest.raises(ConflictError):
        await _give(t)
    assert await _active(t) is None


async def test_no_transaction_is_open_while_github_is_asked(live: TwoTenants) -> None:
    """While the question is out, another connection takes every row the
    request touches before or after, without waiting."""
    await _give(live)
    taken: list[str] = []

    async def take_everything() -> None:
        async with live.world.factory() as session, session.begin():
            for table, column, value in (
                ("users", "id", live.alice.user_id),
                ("repo_access", "user_id", live.alice.user_id),
                ("repositories", "id", live.repo_a),
                ("installations", "github_installation_id", INSTALLATION_ID),
                ("repo_consents", "repository_id", live.repo_a),
            ):
                await session.execute(
                    text(
                        f"SELECT 1 FROM {table} WHERE {column} = :value "  # noqa: S608
                        "FOR UPDATE NOWAIT"
                    ),
                    {"value": value},
                )
                taken.append(table)
            waiting = await session.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() "
                    "AND state = 'idle in transaction' AND pid <> pg_backend_pid()"
                )
            )
            assert waiting.scalar_one() == 0
            advisory = await session.execute(
                text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'")
            )
            assert advisory.scalar_one() == 0

    for change in (_give, _withdraw):
        taken.clear()
        _github(live).during_find = take_everything
        await change(live)
        assert len(taken) == 5, change.__name__


# --- At the same moment: sessions that really commit --------------------------------


async def test_many_requests_at_once_leave_one_consent(live: TwoTenants) -> None:
    carol = await _carol(live)

    states = await asyncio.wait_for(
        asyncio.gather(
            *[
                _give(live, user)
                for user in (live.alice, carol, live.alice, carol, live.alice)
            ],
            return_exceptions=True,
        ),
        timeout=30,
    )

    given = [s for s in states if isinstance(s, ConsentState)]
    # Whoever did not get through was told to try again; nobody failed
    # for another reason.
    assert given
    assert all(isinstance(s, ConsentState | ConflictError) for s in states), states
    rows = await _rows(live)
    assert len(rows) == 1
    assert {s.granted_at for s in given} == {rows[0].granted_at}


async def test_giving_and_withdrawing_at_once_never_leave_two_or_hang(
    live: TwoTenants,
) -> None:
    carol = await _carol(live)
    for _round in range(4):
        live.world.clock.advance(seconds=3)
        results = await asyncio.wait_for(
            asyncio.gather(
                _give(live, live.alice),
                _withdraw(live, carol),
                _give(live, carol),
                _withdraw(live, live.alice),
                return_exceptions=True,
            ),
            timeout=30,
        )

        assert all(isinstance(r, ConsentState | ConflictError) for r in results), (
            results
        )
        rows = await _rows(live)
        assert len([row for row in rows if row.revoked_at is None]) <= 1
        # What the service answers is what the database holds.
        state = await _state(live)
        assert state.active is (await _active(live) is not None)


async def test_an_outage_withdrawal_and_a_verified_one_at_once_end_it_once(
    live: TwoTenants,
) -> None:
    carol = await _carol(live)
    await _give(live)
    _down(live, OUTAGE, user=carol)

    results = await asyncio.wait_for(
        asyncio.gather(_withdraw(live, live.alice), _withdraw(live, carol)),
        timeout=30,
    )

    assert [state.active for state in results] == [False, False]
    (row,) = await _rows(live)
    assert row.revoke_reason == "user"
    # On record exactly when it was Carol's unverified one that ended it.
    recorded = await _audit(live)
    assert len(recorded) == (1 if row.revoked_by_user_id == carol.user_id else 0)


# --- What is logged ------------------------------------------------------------------


async def test_the_log_holds_ids_and_fixed_words(t: TwoTenants) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    await _give(t)
    await _withdraw(t)
    t.world.clock.advance(seconds=1)
    await _give(t)
    _down(t, RATE_LIMIT)
    await _withdraw(t)

    lines = [json.loads(line) for line in buffer.getvalue().splitlines()]
    rows = await _rows(t)

    def _fields(event: str) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in line.items() if k not in ("timestamp", "level", "logger")}
            for line in lines
            if line["event"] == event
        ]

    assert _fields("consent_given") == [
        {
            "event": "consent_given",
            "user_id": t.alice.user_id,
            "repository_id": t.repo_a,
            "consent_id": row.id,
            "text_version": V1,
        }
        for row in rows
    ]
    assert _fields("consent_withdrawn") == [
        {
            "event": "consent_withdrawn",
            "user_id": t.alice.user_id,
            "repository_id": t.repo_a,
            "ended": True,
            "verified_with_github": True,
            "reason": "admin",
        },
        {
            "event": "consent_withdrawn",
            "user_id": t.alice.user_id,
            "repository_id": t.repo_a,
            "ended": True,
            "verified_with_github": False,
            "reason": "github_rate_limited",
        },
    ]
    logged = buffer.getvalue()
    for secret in (ALICE_LOGIN, "dummy-test-only", "Bearer", "OpenAI"):
        assert secret not in logged, secret
    assert "[REDACTED]" not in logged
    assert REPO_C  # (the other tenant's repository never appears above)
