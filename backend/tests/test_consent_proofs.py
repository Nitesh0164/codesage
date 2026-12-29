"""GitHub's answer as evidence: when the data layer takes it, when it
refuses it, and what a withdrawal without it leaves behind.

The world of ``support.authz.two_tenants``:

    installation 4242: repositories 701, 702     installation 5151: 703
    ALICE: 701 admin, 702 read                   BOB: 703 write

plus CAROL, a second administrator of 701.

A proof here is a real one (the real issuer made it), with the moment
"GitHub was asked" chosen by the test. First the rules, on one connection
that is rolled back; then give against withdraw on connections that
really commit.
"""

import asyncio
import dataclasses
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.auth.permissions import Permission
from app.models import AuditLog, RepoConsent
from app.repositories import consents
from app.repositories.consents import (
    PROOF_MAX_AGE,
    ActiveConsent,
    AdminGrantRequiredError,
    ConsentBusyError,
    ConsentTarget,
    StaleProofError,
)
from app.repositories.context import (
    LiveAdminProof,
    SystemContext,
    UserContext,
    issue_admin_context,
    issue_live_admin_proof,
)
from app.services.sessions import SignedInUser
from support.accounts import SessionFactory
from support.authz import ALICE_GITHUB_ID, TwoTenants, two_tenants
from support.consent import proof_for, put_text_into_force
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

TEST = SystemContext("consent_proof_tests")
CAROL_GITHUB_ID = 53535
V1, V2 = "v1", "v2"
ROUTE = "/api/v1/repos/{repo_id}/consent"
MOMENT = timedelta(microseconds=1)


@pytest.fixture
async def t(session_factory: SessionFactory) -> TwoTenants:
    return await two_tenants(session_factory)


@pytest.fixture
async def live(committing_sessions: SessionFactory) -> TwoTenants:
    """The same world, in sessions that really commit."""
    return await two_tenants(committing_sessions)


# --- Helpers ---------------------------------------------------------------------


async def _carol(t: TwoTenants) -> SignedInUser:
    carol = await t.world.user(CAROL_GITHUB_ID, "carol-login-marker")
    await t.world.sync(carol, i4242={REPO_A: "admin"})
    return carol


async def _asked(
    t: TwoTenants,
    user: SignedInUser | None = None,
    repository_id: int | None = None,
    *,
    ago: timedelta = timedelta(0),
) -> LiveAdminProof:
    """GitHub said "admin" ``ago`` before the test's present."""
    return await proof_for(
        t.world.factory,
        user or t.alice,
        repository_id or t.repo_a,
        t.world.clock() - ago,
    )


async def _give(
    t: TwoTenants,
    user: SignedInUser | None = None,
    repository_id: int | None = None,
    *,
    proof: Any = None,
    version: str = V1,
    needed: Permission = Permission.ADMIN,
) -> ActiveConsent | None:
    """Record a consent now. Without ``proof``: GitHub was asked just now."""
    if proof is None:
        proof = await _asked(t, user, repository_id)
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, user or t.alice, repository_id or t.repo_a, needed
        )
        return await consents.record_consent(
            session, grant, version=version, proof=proof, now=t.world.clock()
        )


async def _withdraw(
    t: TwoTenants,
    user: SignedInUser | None = None,
    repository_id: int | None = None,
    *,
    proof: Any = None,
    needed: Permission = Permission.ADMIN,
) -> bool:
    if proof is None:
        proof = await _asked(t, user, repository_id)
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, user or t.alice, repository_id or t.repo_a, needed
        )
        return await consents.withdraw_consent(
            session, grant, proof=proof, now=t.world.clock()
        )


async def _withdraw_unverified(
    t: TwoTenants,
    user: SignedInUser | None = None,
    repository_id: int | None = None,
    *,
    reason: Any = "github_unavailable",
    request_id: str = "request-0001",
    needed: Permission = Permission.ADMIN,
) -> bool:
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, user or t.alice, repository_id or t.repo_a, needed
        )
        return await consents.withdraw_consent_unverified(
            session,
            grant,
            reason=reason,
            method="DELETE",
            route=ROUTE,
            request_id=request_id,
            now=t.world.clock(),
        )


async def _active(
    t: TwoTenants, repository_id: int | None = None, *, version: str = V1
) -> ActiveConsent | None:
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


async def _sync_again(
    t: TwoTenants,
    user: SignedInUser | None = None,
    installation: str = "i4242",
    **permissions: str,
) -> None:
    """A user's access as GitHub reports it, one second later (a sync
    that starts at the moment of the one before it is thrown away).
    ``_sync_again(t, r701="admin", r702="admin")``; without permissions:
    Alice's usual ones."""
    t.world.clock.advance(seconds=1)
    listed = {int(name[1:]): role for name, role in permissions.items()}
    await t.world.sync(
        user or t.alice,
        **{installation: listed or {REPO_A: "admin", REPO_B: "read"}},
    )


async def _event(t: TwoTenants, action: str, minute: float, **kwargs: Any) -> None:
    await t.world.events().on_installation(
        envelope("installation", action, at(minute)),
        installation_payload(action, at(minute), **kwargs),
    )


async def _repositories(
    t: TwoTenants,
    action: str,
    minute: float,
    *,
    installation_id: int = INSTALLATION_ID,
) -> None:
    await t.world.events().on_installation_repositories(
        envelope(
            "installation_repositories",
            action,
            at(minute),
            installation_id=installation_id,
        ),
        repositories_payload(
            action, at(minute), REPO_A, installation_id=installation_id
        ),
    )


# --- A proof is taken as it should be ----------------------------------------------


async def test_githubs_yes_from_this_moment_records_the_consent(
    t: TwoTenants,
) -> None:
    given = await _give(t)

    (row,) = await _rows(t)
    assert given is not None and given.consent_id == row.id
    assert (row.granted_by_user_id, row.granted_by_github_user_id) == (
        t.alice.user_id,
        ALICE_GITHUB_ID,
    )
    assert await _active(t) == given


async def test_a_proof_is_good_for_one_minute_and_not_a_moment_longer(
    t: TwoTenants,
) -> None:
    assert timedelta(seconds=60) == PROOF_MAX_AGE
    too_old = await _asked(t, ago=PROOF_MAX_AGE + MOMENT)
    just_right = await _asked(t, ago=PROOF_MAX_AGE)

    with pytest.raises(StaleProofError, match="too old"):
        await _give(t, proof=too_old)
    assert await _rows(t) == []

    assert await _give(t, proof=just_right) is not None

    with pytest.raises(StaleProofError, match="too old"):
        await _withdraw(t, proof=too_old)
    assert await _active(t) is not None
    assert await _withdraw(t, proof=just_right) is True


async def test_a_proof_from_a_clock_ahead_of_ours_is_refused(t: TwoTenants) -> None:
    # "GitHub will be asked in a moment" proves nothing about now.
    ahead = await _asked(t, ago=-MOMENT)

    with pytest.raises(StaleProofError, match="too old"):
        await _give(t, proof=ahead)
    assert await _rows(t) == []

    await _give(t)
    with pytest.raises(StaleProofError, match="too old"):
        await _withdraw(t, proof=ahead)
    assert await _active(t) is not None


async def test_somebody_elses_proof_is_refused(t: TwoTenants) -> None:
    carol = await _carol(t)
    carols = await _asked(t, carol)

    # GitHub said "admin" about Carol. That says nothing about Alice.
    with pytest.raises(StaleProofError, match="another user"):
        await _give(t, t.alice, proof=carols)
    assert await _rows(t) == []

    await _give(t)
    with pytest.raises(StaleProofError, match="another user"):
        await _withdraw(t, t.alice, proof=carols)
    assert await _active(t) is not None


async def test_a_proof_about_another_repository_is_refused(t: TwoTenants) -> None:
    about_b = await _asked(t, t.alice, t.repo_b)

    with pytest.raises(StaleProofError, match="another place"):
        await _give(t, t.alice, t.repo_a, proof=about_b)
    assert await _rows(t) == []

    await _give(t)
    with pytest.raises(StaleProofError, match="another place"):
        await _withdraw(t, t.alice, t.repo_a, proof=about_b)
    assert await _active(t) is not None


async def test_a_proof_about_another_installation_is_refused(t: TwoTenants) -> None:
    # The same repository, asked about under the other tenant's
    # installation (where it was, or where somebody claims it is).
    elsewhere = issue_live_admin_proof(
        user_id=t.alice.user_id,
        github_repository_id=REPO_A,
        github_installation_id=OTHER_INSTALLATION_ID,
        answered="admin",
        asked_at=t.world.clock(),
    )

    with pytest.raises(StaleProofError, match="another place"):
        await _give(t, proof=elsewhere)
    assert await _rows(t) == []

    await _give(t)
    with pytest.raises(StaleProofError, match="another place"):
        await _withdraw(t, proof=elsewhere)
    assert await _active(t) is not None


@dataclasses.dataclass(frozen=True)
class _Lookalike:
    user_id: int
    github_repository_id: int = REPO_A
    github_installation_id: int = INSTALLATION_ID
    asked_at: datetime = at(0)


@pytest.mark.parametrize(
    "make",
    [
        lambda t: None,
        lambda t: True,
        lambda t: "admin",
        lambda t: {"user_id": t.alice.user_id, "answered": "admin"},
        lambda t: _Lookalike(user_id=t.alice.user_id, asked_at=t.world.clock()),
        lambda t: UserContext(t.alice.user_id),
        lambda t: TEST,
        lambda t: issue_admin_context(
            user_id=t.alice.user_id,
            github_user_id=ALICE_GITHUB_ID,
            admin_github_ids={ALICE_GITHUB_ID},
        ),
    ],
    ids=["nothing", "true", "text", "dict", "lookalike", "user", "system", "admin"],
)
async def test_nothing_but_a_real_proof_is_evidence(t: TwoTenants, make: Any) -> None:
    # Not the system, and not even an administrator of CodeSage itself.
    with pytest.raises(TypeError, match="a LiveAdminProof is required"):
        await _give(t, proof=make(t) or False)
    assert await _rows(t) == []

    await _give(t)
    with pytest.raises(TypeError, match="a LiveAdminProof is required"):
        await _withdraw(t, proof=make(t) or False)
    assert await _active(t) is not None


async def test_a_proof_does_not_make_up_for_a_missing_permission(
    t: TwoTenants,
) -> None:
    # Alice only reads repository 702. GitHub's yes about it (which could
    # not be had honestly) changes nothing: the stored permission counts
    # too.
    proof = await _asked(t, t.alice, t.repo_b)

    with pytest.raises(AdminGrantRequiredError):
        await _give(t, t.alice, t.repo_b, proof=proof, needed=Permission.READ)
    with pytest.raises(AdminGrantRequiredError):
        await _withdraw(t, t.alice, t.repo_b, proof=proof, needed=Permission.READ)
    with pytest.raises(AdminGrantRequiredError):
        await _withdraw_unverified(t, t.alice, t.repo_b, needed=Permission.READ)

    assert await _rows(t) == []
    assert await _audit(t) == []


async def test_the_permission_is_looked_at_before_the_proof(t: TwoTenants) -> None:
    # Whoever has no admin grant learns nothing about what a proof needs.
    with pytest.raises(AdminGrantRequiredError):
        await _give(t, t.alice, t.repo_b, proof="nonsense", needed=Permission.READ)


# --- What ended after GitHub was asked stays ended --------------------------------


async def _by_withdrawal(t: TwoTenants) -> None:
    assert await _withdraw(t) is True


async def _by_unverified_withdrawal(t: TwoTenants) -> None:
    assert await _withdraw_unverified(t) is True


async def _by_removal_and_return(t: TwoTenants) -> None:
    await _repositories(t, "removed", 5)
    await _repositories(t, "added", 6)
    await _sync_again(t)


async def _by_suspension_and_lifting(t: TwoTenants) -> None:
    await _event(t, "suspend", 5, suspended_at=at(5))
    await _event(t, "unsuspend", 6)
    await _sync_again(t)


async def _by_transfer_and_return(t: TwoTenants) -> None:
    await _repositories(t, "added", 5, installation_id=OTHER_INSTALLATION_ID)
    await _repositories(t, "added", 6)
    await _sync_again(t)


_ENDINGS = [
    (_by_withdrawal, "user"),
    (_by_unverified_withdrawal, "user"),
    (_by_removal_and_return, "repository_removed"),
    (_by_suspension_and_lifting, "installation_suspended"),
    (_by_transfer_and_return, "repository_moved"),
]


@pytest.mark.parametrize(
    ("ending", "reason"),
    _ENDINGS,
    ids=["withdrawn", "withdrawn unverified", "removed", "suspended", "transferred"],
)
async def test_a_proof_from_before_an_ending_cannot_bring_the_consent_back(
    t: TwoTenants, ending: Any, reason: str
) -> None:
    """The request was on its way; then the consent ended; then the
    request arrives. Everything else about it is in order: the same user,
    the same place, GitHub said yes, and less than a minute ago."""
    await _give(t)
    t.world.clock.advance(seconds=5)
    before = await _asked(t)
    t.world.clock.advance(seconds=5)

    await ending(t)

    t.world.clock.advance(seconds=5)
    (ended,) = await _rows(t)
    assert ended.revoke_reason == reason
    assert ended.revoked_at is not None and ended.revoked_at > before.asked_at
    with pytest.raises(StaleProofError, match="ended after GitHub was asked"):
        await _give(t, proof=before)

    assert [row.id for row in await _rows(t)] == [ended.id]
    assert await _active(t) is None
    # Asking GitHub again, after the ending, is a new decision.
    again = await _give(t)
    assert again is not None and again.consent_id != ended.id


async def test_an_ending_at_the_very_moment_github_was_asked_wins(
    t: TwoTenants,
) -> None:
    await _give(t)
    t.world.clock.advance(seconds=5)
    at_that_moment = await _asked(t)
    assert await _withdraw(t) is True
    (ended,) = await _rows(t)
    assert ended.revoked_at == at_that_moment.asked_at

    # A tie goes to the ending.
    with pytest.raises(StaleProofError, match="ended after GitHub was asked"):
        await _give(t, proof=at_that_moment)

    t.world.clock.advance(microseconds=1)
    assert await _give(t) is not None


async def test_an_ending_before_github_was_asked_is_history(t: TwoTenants) -> None:
    await _give(t)
    assert await _withdraw(t) is True
    t.world.clock.advance(seconds=1)

    assert await _give(t) is not None

    assert [row.revoke_reason for row in await _rows(t)] == ["user", None]


async def test_a_consent_replaced_by_a_newer_one_is_not_an_ending(
    t: TwoTenants,
) -> None:
    carol = await _carol(t)
    await _give(t, version=V1)
    t.world.clock.advance(seconds=5)
    alices = await _asked(t)
    t.world.clock.advance(seconds=5)
    await put_text_into_force(t.world.factory, V2)
    # The text changed; Carol accepts the new one first. That ends the
    # old consent ("superseded") after Alice's question was sent.
    carols = await _give(t, carol, version=V2)

    t.world.clock.advance(seconds=5)
    answer = await _give(t, proof=alices, version=V2)

    # Alice's request is not refused: nothing was taken away. It finds
    # Carol's consent.
    assert answer == carols
    assert [row.revoke_reason for row in await _rows(t)] == ["superseded", None]


async def test_an_ending_in_another_repository_does_not_matter(t: TwoTenants) -> None:
    await _sync_again(t, r701="admin", r702="admin")
    await _give(t, t.alice, t.repo_b)
    t.world.clock.advance(seconds=5)
    before = await _asked(t, t.alice, t.repo_a)
    t.world.clock.advance(seconds=5)
    assert await _withdraw(t, t.alice, t.repo_b) is True

    given = await _give(t, t.alice, t.repo_a, proof=before)

    assert given is not None and given.repository_id == t.repo_a


# --- Withdrawing with GitHub's word ----------------------------------------------


async def test_a_confirmed_withdrawal_is_in_the_users_name_and_not_in_the_audit_log(
    t: TwoTenants,
) -> None:
    await _give(t)
    t.world.clock.advance(seconds=30)

    assert await _withdraw(t) is True

    (row,) = await _rows(t)
    assert (row.revoke_reason, row.revoked_by_user_id, row.revoked_at) == (
        "user",
        t.alice.user_id,
        t.world.clock(),
    )
    # The ordinary case needs no special record: the consent row says it.
    assert await _audit(t) == []


async def test_a_withdrawal_is_not_held_up_by_an_earlier_ending(t: TwoTenants) -> None:
    # Unlike giving: a proof from before an ending is still good enough to
    # END something. Withdrawing can only ever switch off.
    await _give(t)
    t.world.clock.advance(seconds=5)
    before = await _asked(t)
    t.world.clock.advance(seconds=5)
    assert await _withdraw(t) is True
    t.world.clock.advance(seconds=5)
    await _give(t)

    assert await _withdraw(t, proof=before) is True

    assert await _active(t) is None


async def test_withdrawing_for_access_that_no_longer_holds_writes_nothing(
    t: TwoTenants,
) -> None:
    await _give(t)
    proof = await _asked(t)
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_a, Permission.ADMIN
        )
        # Between the check and the write, the repository is taken away.
        await session.execute(
            text("UPDATE repositories SET removed_at = now() WHERE id = :repo"),
            {"repo": t.repo_a},
        )

        ended = await consents.withdraw_consent(
            session, grant, proof=proof, now=t.world.clock()
        )

    assert ended is False
    # The row is left for the event that removed the repository to end.
    (row,) = await _rows(t)
    assert row.revoked_at is None


# --- Withdrawing without GitHub's word: on the record -------------------------------


@pytest.mark.parametrize(
    ("reason", "action"),
    [
        ("github_unavailable", "consent.withdraw_unverified.github_unavailable"),
        ("github_rate_limited", "consent.withdraw_unverified.github_rate_limited"),
    ],
)
async def test_an_unverified_withdrawal_ends_the_consent_and_is_recorded(
    t: TwoTenants, reason: str, action: str
) -> None:
    await _give(t)
    t.world.clock.advance(seconds=30)

    ended = await _withdraw_unverified(t, reason=reason, request_id="request-4711")

    assert ended is True
    (row,) = await _rows(t)
    assert (row.revoke_reason, row.revoked_by_user_id, row.revoked_at) == (
        "user",
        t.alice.user_id,
        t.world.clock(),
    )
    assert await _active(t) is None
    # Exactly one row, and everything in it comes from the grant, the
    # route and the clock: who, what, on which repository, when.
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


async def test_the_record_names_whoever_withdrew(t: TwoTenants) -> None:
    carol = await _carol(t)
    await _give(t, t.alice)

    assert await _withdraw_unverified(t, carol) is True

    (row,) = await _rows(t)
    (entry,) = await _audit(t)
    assert row.granted_by_user_id == t.alice.user_id
    assert row.revoked_by_user_id == carol.user_id
    assert (entry.actor_user_id, entry.actor_github_user_id) == (
        carol.user_id,
        CAROL_GITHUB_ID,
    )


@pytest.mark.parametrize(
    "reason",
    [
        "denied",
        "not_admin",
        "not_listed",
        "token_rejected",
        "installation_refused",
        "no_token",
        "listing_too_large",
        "token_unreadable",
        "refresh_refused",
        "admin",
        "",
        "GITHUB_UNAVAILABLE",
        "github_unavailable ",
        None,
        True,
    ],
)
async def test_no_other_reason_withdraws_without_githubs_word(
    t: TwoTenants, reason: Any
) -> None:
    # Above all: never after GitHub said no.
    await _give(t)

    with pytest.raises(ValueError, match="not a reason"):
        await _withdraw_unverified(t, reason=reason)

    assert await _active(t) is not None
    assert await _audit(t) == []


async def test_nothing_to_withdraw_leaves_no_record(t: TwoTenants) -> None:
    assert await _withdraw_unverified(t) is False
    assert await _audit(t) == []

    await _give(t)
    assert await _withdraw_unverified(t) is True
    # A second time: nothing is left to end, and nothing more is recorded.
    assert await _withdraw_unverified(t, request_id="request-0002") is False

    assert [entry.request_id for entry in await _audit(t)] == ["request-0001"]


async def test_withdrawal_and_record_are_stored_together_or_not_at_all(
    t: TwoTenants,
) -> None:
    await _give(t)

    # A request id the audit log cannot hold: the record fails ...
    with pytest.raises(DBAPIError):
        await _withdraw_unverified(t, request_id="x" * 65)

    # ... and takes the withdrawal with it. No unrecorded withdrawal.
    (row,) = await _rows(t)
    assert row.revoked_at is None
    assert await _active(t) is not None
    assert await _audit(t) == []


async def test_an_unverified_withdrawal_touches_one_repository_only(
    t: TwoTenants,
) -> None:
    await _sync_again(t, t.bob, "i5151", r703="admin")
    await _give(t, t.alice, t.repo_a)
    await _give(t, t.bob, t.repo_c)

    assert await _withdraw_unverified(t, t.alice, t.repo_a) is True

    assert await _active(t, t.repo_a) is None
    assert await _active(t, t.repo_c) is not None
    (entry,) = await _audit(t)
    assert entry.target_id == t.repo_a


# --- What a change is about -----------------------------------------------------------


async def _target(
    t: TwoTenants,
    user: SignedInUser | None = None,
    repository_id: int | None = None,
    *,
    needed: Permission = Permission.ADMIN,
) -> ConsentTarget | None:
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, user or t.alice, repository_id or t.repo_a, needed
        )
        return await consents.consent_target(session, grant)


async def test_the_target_is_githubs_ids_of_the_grants_repository(
    t: TwoTenants,
) -> None:
    assert await _target(t) == ConsentTarget(
        github_repository_id=REPO_A,
        github_installation_id=INSTALLATION_ID,
        has_open_consent=False,
    )
    await _sync_again(t, t.bob, "i5151", r703="admin")
    assert await _target(t, t.bob, t.repo_c) == ConsentTarget(
        github_repository_id=703,
        github_installation_id=OTHER_INSTALLATION_ID,
        has_open_consent=False,
    )


async def test_the_target_says_whether_there_is_anything_to_withdraw(
    t: TwoTenants,
) -> None:
    await _give(t, version=V1)
    found = await _target(t)
    assert found is not None and found.has_open_consent is True

    # Open is open, also for a text that is not the current one any more:
    # it does not count, and it can still be withdrawn.
    assert await _active(t, version=V2) is None
    found = await _target(t)
    assert found is not None and found.has_open_consent is True

    await _withdraw(t)
    found = await _target(t)
    assert found is not None and found.has_open_consent is False


async def test_the_target_of_one_repository_ignores_the_consent_of_another(
    t: TwoTenants,
) -> None:
    await _sync_again(t, r701="admin", r702="admin")
    await _give(t, t.alice, t.repo_b)

    found = await _target(t, t.alice, t.repo_a)

    assert found is not None and found.has_open_consent is False


async def test_the_target_is_for_administrators(t: TwoTenants) -> None:
    with pytest.raises(AdminGrantRequiredError):
        await _target(t, t.alice, t.repo_b, needed=Permission.READ)


async def test_there_is_no_target_for_access_that_no_longer_holds(
    t: TwoTenants,
) -> None:
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_a, Permission.ADMIN
        )
        await session.execute(
            text("UPDATE repositories SET removed_at = now() WHERE id = :repo"),
            {"repo": t.repo_a},
        )

        assert await consents.consent_target(session, grant) is None


# --- Give against withdraw: sessions that really commit -----------------------------


async def _is_waiting(task: "asyncio.Task[Any]", seconds: float = 0.6) -> bool:
    _, pending = await asyncio.wait({task}, timeout=seconds)
    return bool(pending)


async def test_a_consent_that_meets_a_withdrawal_under_way_does_not_undo_it(
    live: TwoTenants,
) -> None:
    """THE race: Carol withdraws while Alice's consent request, verified
    before, is about to be written. Without taking turns, Alice's check
    "nothing ended since" would run before Carol's commit and her insert
    after it: the consent would be back a moment after it was withdrawn."""
    carol = await _carol(live)
    await _give(live, live.alice)
    live.world.clock.advance(seconds=5)
    alices = await _asked(live, live.alice)
    live.world.clock.advance(seconds=5)
    carols = await _asked(live, carol)

    async with live.world.factory() as session, session.begin():
        grant = await live.world.authorizer().require_repo_access(
            session, carol, live.repo_a, Permission.ADMIN
        )
        assert await consents.withdraw_consent(
            session, grant, proof=carols, now=live.world.clock()
        )
        # Not committed yet. Alice's request arrives.
        consent = asyncio.create_task(_give(live, live.alice, proof=alices))
        try:
            assert await _is_waiting(consent)
        except BaseException:
            consent.cancel()
            raise

    with pytest.raises(StaleProofError, match="ended after GitHub was asked"):
        await asyncio.wait_for(consent, timeout=10)
    (row,) = await _rows(live)
    assert (row.revoke_reason, row.revoked_by_user_id) == ("user", carol.user_id)
    assert await _active(live) is None


async def test_a_withdrawal_waits_for_a_consent_under_way_and_then_ends_it(
    live: TwoTenants,
) -> None:
    carol = await _carol(live)
    alices = await _asked(live, live.alice)

    async with live.world.factory() as session, session.begin():
        grant = await live.world.authorizer().require_repo_access(
            session, live.alice, live.repo_a, Permission.ADMIN
        )
        given = await consents.record_consent(
            session, grant, version=V1, proof=alices, now=live.world.clock()
        )
        assert given is not None
        # Not committed yet. Carol withdraws: there is nothing to see yet,
        # and she must not be told "nothing to withdraw".
        withdrawal = asyncio.create_task(_withdraw(live, carol))
        try:
            assert await _is_waiting(withdrawal)
        except BaseException:
            withdrawal.cancel()
            raise

    assert await asyncio.wait_for(withdrawal, timeout=10) is True
    (row,) = await _rows(live)
    assert row.id == given.consent_id
    assert (row.revoke_reason, row.revoked_by_user_id) == ("user", carol.user_id)
    assert await _active(live) is None


async def test_an_unverified_withdrawal_takes_its_turn_too(live: TwoTenants) -> None:
    carol = await _carol(live)
    alices = await _asked(live, live.alice)

    async with live.world.factory() as session, session.begin():
        grant = await live.world.authorizer().require_repo_access(
            session, live.alice, live.repo_a, Permission.ADMIN
        )
        await consents.record_consent(
            session, grant, version=V1, proof=alices, now=live.world.clock()
        )
        withdrawal = asyncio.create_task(_withdraw_unverified(live, carol))
        try:
            assert await _is_waiting(withdrawal)
        except BaseException:
            withdrawal.cancel()
            raise

    assert await asyncio.wait_for(withdrawal, timeout=10) is True
    assert await _active(live) is None
    assert len(await _audit(live)) == 1


async def test_the_turn_is_per_repository(live: TwoTenants) -> None:
    await _sync_again(live, r701="admin", r702="admin")
    proof = await _asked(live, live.alice, live.repo_a)

    async with live.world.factory() as session, session.begin():
        grant = await live.world.authorizer().require_repo_access(
            session, live.alice, live.repo_a, Permission.ADMIN
        )
        await consents.record_consent(
            session, grant, version=V1, proof=proof, now=live.world.clock()
        )

        # Repository 702 is nobody's business here: it does not wait.
        other = await asyncio.wait_for(_give(live, live.alice, live.repo_b), timeout=10)

    assert other is not None and other.repository_id == live.repo_b


async def test_two_withdrawals_at_the_same_moment_end_it_once(
    live: TwoTenants,
) -> None:
    carol = await _carol(live)
    await _give(live)

    results = await asyncio.wait_for(
        asyncio.gather(
            _withdraw(live, live.alice),
            _withdraw_unverified(live, carol),
            _withdraw(live, carol),
            _withdraw_unverified(live, live.alice),
        ),
        timeout=30,
    )

    assert sorted(results) == [False, False, False, True]
    (row,) = await _rows(live)
    assert row.revoke_reason == "user"
    # On record only if it was one of the unverified two that ended it.
    recorded = len(await _audit(live))
    assert recorded == (1 if results[1] or results[3] else 0)


async def test_giving_withdrawing_and_an_event_together_neither_hang_nor_restore(
    live: TwoTenants,
) -> None:
    """Everybody at once, several times over. Whatever the order: nobody
    waits for ever (no deadlock), and after the event has taken the
    repository away, nothing counts."""
    carol = await _carol(live)
    for _round in range(3):
        live.world.clock.advance(seconds=2)
        results = await asyncio.wait_for(
            asyncio.gather(
                _give(live, live.alice),
                _withdraw(live, carol),
                _give(live, carol),
                _withdraw_unverified(live, live.alice),
                return_exceptions=True,
            ),
            timeout=30,
        )
        for result in results:
            assert not isinstance(result, BaseException) or isinstance(
                result, StaleProofError | ConsentBusyError
            ), result
        assert len([r for r in await _rows(live) if r.revoked_at is None]) <= 1

    live.world.clock.advance(seconds=2)
    before = await _asked(live, live.alice)
    last = await asyncio.wait_for(
        asyncio.gather(
            _give(live, live.alice, proof=before),
            _repositories(live, "removed", 9),
            _withdraw(live, carol),
            return_exceptions=True,
        ),
        timeout=30,
    )

    # The event itself went through.
    assert last[1] is None
    assert [row for row in await _rows(live) if row.revoked_at is None] == []
    assert await _active(live) is None
