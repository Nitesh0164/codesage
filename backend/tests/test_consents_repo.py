"""Consent records on PostgreSQL: who may give one, when it counts, and
what ends it for good.

The world of ``support.authz.two_tenants``:

    installation 4242: repositories 701, 702     installation 5151: 703
    ALICE: 701 admin, 702 read                   BOB: 703 write

plus CAROL, a second administrator of 701, where a test needs one.

The rules first (one connection, everything rolled back), then the races
(sessions that really commit, each on its own connection).
"""

import asyncio
import inspect
import io
import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.auth.permissions import Permission
from app.core.errors import NotFoundError
from app.core.logging import configure_logging
from app.models import RepoConsent
from app.repositories import consents
from app.repositories.consents import (
    ActiveConsent,
    AdminGrantRequiredError,
    ConsentBusyError,
    TextNotInForceError,
)
from app.repositories.context import (
    LiveAdminProof,
    RepoGrant,
    StaleGrantError,
    SystemContext,
    UserContext,
)
from app.services.sessions import SignedInUser
from support.accounts import SessionFactory
from support.authz import ALICE_GITHUB_ID, TwoTenants, two_tenants
from support.consent import proof_for, put_text_into_force
from support.installations import (
    INSTALLATION_ID,
    LOGIN_MARKER,
    OTHER_INSTALLATION_ID,
    REPO_A,
    REPO_B,
    REPO_C,
    REPO_NAME_MARKER,
    at,
    envelope,
    installation_payload,
    repositories_payload,
)

TEST = SystemContext("consent_tests")
CAROL_GITHUB_ID = 53535
CAROL_LOGIN = "carol-login-marker"
# The text that is shown, and a later one. The data layer does not know
# which texts exist (the settings do); it only compares versions.
V1, V2 = "v1", "v2"


@pytest.fixture
async def t(session_factory: SessionFactory) -> TwoTenants:
    return await two_tenants(session_factory)


@pytest.fixture
async def live(committing_sessions: SessionFactory) -> TwoTenants:
    """The same world, in sessions that really commit."""
    return await two_tenants(committing_sessions)


# --- Helpers ---------------------------------------------------------------------


async def _carol(t: TwoTenants) -> SignedInUser:
    """A second administrator of repository 701."""
    carol = await t.world.user(CAROL_GITHUB_ID, CAROL_LOGIN)
    await t.world.sync(carol, i4242={REPO_A: "admin"})
    return carol


async def _give(
    t: TwoTenants,
    user: SignedInUser | None = None,
    repository_id: int | None = None,
    *,
    version: str = V1,
    needed: Permission = Permission.ADMIN,
) -> ActiveConsent | None:
    """What the consent service does once GitHub has said "admin": check
    the stored permission, then record with the proof."""
    proof = await _proof(t, user, repository_id)
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, user or t.alice, repository_id or t.repo_a, needed
        )
        return await consents.record_consent(
            session, grant, version=version, proof=proof, now=t.world.clock()
        )


async def _proof(
    t: TwoTenants,
    user: SignedInUser | None = None,
    repository_id: int | None = None,
) -> LiveAdminProof:
    """GitHub said "admin" at this very moment (the test's clock)."""
    return await proof_for(
        t.world.factory, user or t.alice, repository_id or t.repo_a, t.world.clock()
    )


async def _withdraw(
    t: TwoTenants,
    user: SignedInUser | None = None,
    repository_id: int | None = None,
    *,
    needed: Permission = Permission.ADMIN,
) -> bool:
    proof = await _proof(t, user, repository_id)
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, user or t.alice, repository_id or t.repo_a, needed
        )
        return await consents.withdraw_consent(
            session, grant, proof=proof, now=t.world.clock()
        )


async def _active(
    t: TwoTenants, repository_id: int | None = None, *, version: str = V1
) -> ActiveConsent | None:
    """The question a review job asks before it touches a pull request."""
    async with t.world.factory() as session, session.begin():
        return await consents.active_consent_for_repository(
            session, TEST, repository_id or t.repo_a, current_version=version
        )


async def _rows(t: TwoTenants) -> list[RepoConsent]:
    async with t.world.factory() as session:
        found = await session.execute(select(RepoConsent).order_by(RepoConsent.id))
        return list(found.scalars())


async def _repository_row_id(t: TwoTenants, github_repository_id: int) -> int:
    async with t.world.factory() as session:
        found = await session.execute(
            text("SELECT id FROM repositories WHERE github_repository_id = :id"),
            {"id": github_repository_id},
        )
        return int(found.scalar_one())


async def _installation_row_id(t: TwoTenants, github_installation_id: int) -> int:
    async with t.world.factory() as session:
        found = await session.execute(
            text("SELECT id FROM installations WHERE github_installation_id = :id"),
            {"id": github_installation_id},
        )
        return int(found.scalar_one())


async def _remove(
    t: TwoTenants,
    *repositories: int,
    minute: float = 5,
    received: datetime | None = None,
) -> None:
    """``minute`` is GitHub's clock, ``received`` ours (see below)."""
    await t.world.events().on_installation_repositories(
        envelope("installation_repositories", "removed", received or at(minute)),
        repositories_payload("removed", at(minute), *repositories),
    )


async def _add(
    t: TwoTenants,
    *repositories: int,
    minute: float,
    installation_id: int = INSTALLATION_ID,
    received: datetime | None = None,
) -> None:
    """Repositories arrive in an installation. For a repository that is in
    another installation today, this is a transfer."""
    await t.world.events().on_installation_repositories(
        envelope(
            "installation_repositories",
            "added",
            received or at(minute),
            installation_id=installation_id,
        ),
        repositories_payload(
            "added", at(minute), *repositories, installation_id=installation_id
        ),
    )


async def _installation(
    t: TwoTenants,
    action: str,
    minute: float,
    *,
    installation_id: int = INSTALLATION_ID,
    suspended: bool = False,
    received: datetime | None = None,
) -> None:
    """``minute`` is GitHub's clock; ``received`` is ours (when the
    delivery came in), where a test needs the two to differ."""
    await t.world.events().on_installation(
        envelope(
            "installation",
            action,
            received or at(minute),
            installation_id=installation_id,
        ),
        installation_payload(
            action,
            at(minute),
            installation_id=installation_id,
            suspended_at=at(minute) if suspended else None,
        ),
    )


async def _resync(t: TwoTenants) -> None:
    """Alice's access as GitHub reports it again, a minute later."""
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: "read"})


# --- Off by default ----------------------------------------------------------------


async def test_no_repository_has_consent_until_somebody_gives_it(
    t: TwoTenants,
) -> None:
    # Installed, signed in, access synced: and still nothing is allowed.
    assert await _rows(t) == []
    for repository_id in (t.repo_a, t.repo_b, t.repo_c):
        assert await _active(t, repository_id) is None


async def test_installation_events_never_create_a_consent(t: TwoTenants) -> None:
    await _add(t, 801, 802, minute=2)
    await _remove(t, 801, minute=3)
    await _add(t, 801, minute=4)
    await _installation(t, "suspend", 5, suspended=True)
    await _installation(t, "unsuspend", 6)
    # An "unsuspend" hands out nothing either, late "suspend" or not.
    await _installation(t, "suspend", 5, suspended=True)
    await _installation(t, "deleted", 7)

    assert await _rows(t) == []


async def test_consent_for_one_repository_says_nothing_about_another(
    t: TwoTenants,
) -> None:
    await _give(t)

    assert await _active(t, t.repo_a) is not None
    # Not the neighbour in the same installation, not the other tenant's.
    assert await _active(t, t.repo_b) is None
    assert await _active(t, t.repo_c) is None


# --- Giving consent ------------------------------------------------------------------


async def test_an_administrator_gives_consent(t: TwoTenants) -> None:
    given = await _give(t)

    (row,) = await _rows(t)
    assert given == ActiveConsent(
        consent_id=row.id,
        repository_id=t.repo_a,
        consent_text_version=V1,
        granted_by_user_id=t.alice.user_id,
        granted_at=t.world.clock(),
    )
    assert await _active(t) == given
    # Who, as GitHub knows them, and under which installation: both are
    # kept in the record itself.
    assert row.granted_by_github_user_id == ALICE_GITHUB_ID
    assert row.installation_id == await _installation_row_id(t, INSTALLATION_ID)
    assert (row.revoked_at, row.revoked_by_user_id, row.revoke_reason) == (
        None,
        None,
        None,
    )


@pytest.mark.parametrize("held", ["read", "triage", "write", "maintain"])
async def test_a_user_below_admin_cannot_give_or_withdraw(
    t: TwoTenants, held: str
) -> None:
    # Carol holds `held` on 701 and is checked for exactly that: a real
    # grant, issued by the real check, one step short of "admin".
    carol = await t.world.user(CAROL_GITHUB_ID, CAROL_LOGIN)
    await t.world.sync(carol, i4242={REPO_A: held})
    await _give(t)

    with pytest.raises(AdminGrantRequiredError):
        await _give(t, carol, needed=Permission(held))
    with pytest.raises(AdminGrantRequiredError):
        await _withdraw(t, carol, needed=Permission(held))

    # Alice's consent is still the only record, and still counts.
    (row,) = await _rows(t)
    assert row.granted_by_user_id == t.alice.user_id
    assert await _active(t) is not None


async def test_what_counts_is_the_permission_held_not_the_one_asked_for(
    t: TwoTenants,
) -> None:
    # A grant records what the user HOLDS. Alice was only checked for
    # "read" here, and she is an administrator all the same.
    assert await _give(t, needed=Permission.READ) is not None
    assert await _withdraw(t, needed=Permission.READ) is True


async def test_who_is_not_an_administrator_cannot_consent(t: TwoTenants) -> None:
    # Alice reads 702, Bob writes 703: neither gets as far as a grant.
    for user, repository_id in ((t.alice, t.repo_b), (t.bob, t.repo_c)):
        with pytest.raises(NotFoundError):
            await _give(t, user, repository_id)
    # And nobody consents for a repository of another tenant.
    with pytest.raises(NotFoundError):
        await _give(t, t.bob, t.repo_a)

    assert await _rows(t) == []


@pytest.mark.parametrize(
    "ctx",
    [TEST, UserContext(1), 1, None, "admin", object()],
    ids=["system", "user", "number", "nothing", "text", "object"],
)
async def test_only_a_grant_can_give_or_withdraw(t: TwoTenants, ctx: Any) -> None:
    # Not even the system, and not even with GitHub's word: consent is
    # given by a person who was checked in this transaction.
    proof, now = await _proof(t), t.world.clock()
    async with t.world.factory() as session, session.begin():
        with pytest.raises(TypeError, match="a RepoGrant is required"):
            await consents.record_consent(
                session, ctx, version=V1, proof=proof, now=now
            )
        with pytest.raises(TypeError, match="a RepoGrant is required"):
            await consents.withdraw_consent(session, ctx, proof=proof, now=now)
        with pytest.raises(TypeError, match="a RepoGrant is required"):
            await consents.withdraw_consent_unverified(
                session,
                ctx,
                reason="github_unavailable",
                method="DELETE",
                route="/api/v1/repos/{repo_id}/consent",
                request_id="test",
                now=now,
            )
        with pytest.raises(TypeError, match="a RepoGrant is required"):
            await consents.consent_target(session, ctx)
        with pytest.raises(TypeError, match="a RepoGrant is required"):
            await consents.active_consent_for_grant(session, ctx, current_version=V1)

    assert await _rows(t) == []


async def test_a_grant_from_another_request_is_refused(t: TwoTenants) -> None:
    async with t.world.factory() as session, session.begin():
        earlier = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_a, Permission.ADMIN
        )

    proof, now = await _proof(t), t.world.clock()
    async with t.world.factory() as session, session.begin():
        with pytest.raises(StaleGrantError):
            await consents.record_consent(
                session, earlier, version=V1, proof=proof, now=now
            )
        with pytest.raises(StaleGrantError):
            await consents.withdraw_consent(session, earlier, proof=proof, now=now)
        with pytest.raises(StaleGrantError):
            await consents.consent_target(session, earlier)
        with pytest.raises(StaleGrantError):
            await consents.active_consent_for_grant(
                session, earlier, current_version=V1
            )

    assert await _rows(t) == []


def test_nobody_can_name_another_user_or_repository() -> None:
    # The grant says who and where. There is no argument to say otherwise.
    for function in (
        consents.record_consent,
        consents.withdraw_consent,
        consents.withdraw_consent_unverified,
        consents.consent_target,
    ):
        names = list(inspect.signature(function).parameters)
        assert names[:2] == ["session", "ctx"]
        assert not {"user_id", "repository_id", "installation_id"} & set(names)
    assert list(inspect.signature(consents.record_consent).parameters) == [
        "session",
        "ctx",
        "version",
        "proof",
        "now",
    ]
    assert list(inspect.signature(consents.withdraw_consent).parameters) == [
        "session",
        "ctx",
        "proof",
        "now",
    ]
    # No default: nobody gives or withdraws "without saying" what GitHub
    # answered.
    for function in (consents.record_consent, consents.withdraw_consent):
        proof = inspect.signature(function).parameters["proof"]
        assert proof.kind is inspect.Parameter.KEYWORD_ONLY
        assert proof.default is inspect.Parameter.empty
    assert list(inspect.signature(consents.active_consent_for_grant).parameters) == [
        "session",
        "ctx",
        "current_version",
    ]


async def test_consenting_twice_is_one_consent(t: TwoTenants) -> None:
    first = await _give(t)
    t.world.clock.advance(minutes=10)
    second = await _give(t)

    # The same record, with the time of the first.
    assert second == first
    assert len(await _rows(t)) == 1


async def test_a_second_administrator_finds_the_consent_already_given(
    t: TwoTenants,
) -> None:
    carol = await _carol(t)
    first = await _give(t)

    second = await _give(t, carol)

    assert second == first
    (row,) = await _rows(t)
    assert row.granted_by_user_id == t.alice.user_id


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE repo_access SET permission = 'maintain' WHERE repository_id = :repo",
        "DELETE FROM repo_access WHERE repository_id = :repo",
        "UPDATE repositories SET installation_id = (SELECT id FROM installations "
        "WHERE github_installation_id = 5151) WHERE id = :repo",
        "UPDATE repositories SET removed_at = now() WHERE id = :repo",
        "UPDATE installations SET suspended_at = now() "
        "WHERE github_installation_id = 4242",
        "UPDATE installations SET uninstalled_at = now() "
        "WHERE github_installation_id = 4242",
        "UPDATE users SET access_synced_at = access_synced_at - interval '1 day'",
    ],
    ids=[
        "lowered",
        "access-gone",
        "moved",
        "removed",
        "suspended",
        "uninstalled",
        "access-too-old",
    ],
)
async def test_consent_is_recorded_only_for_access_that_still_holds(
    t: TwoTenants, change: str
) -> None:
    # Between the check and the write, the ground changes. The write reads
    # the access again and records nothing.
    proof = await _proof(t)
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_a, Permission.ADMIN
        )
        parameters = {"repo": t.repo_a} if ":repo" in change else {}
        await session.execute(text(change), parameters)

        given = await consents.record_consent(
            session, grant, version=V1, proof=proof, now=t.world.clock()
        )

        assert given is None

    assert await _rows(t) == []


async def test_the_record_names_the_installation_of_the_access_row(
    t: TwoTenants,
) -> None:
    # Bob's repository 703 lives in the other installation.
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.bob, i5151={REPO_C: "admin"})

    await _give(t, t.bob, t.repo_c)

    (row,) = await _rows(t)
    assert row.installation_id == await _installation_row_id(t, OTHER_INSTALLATION_ID)
    assert row.granted_by_user_id == t.bob.user_id


async def test_each_record_is_about_the_repository_of_its_grant(
    t: TwoTenants,
) -> None:
    # Carol administers one repository in each installation. Each consent
    # must read HER access to THAT repository, not just any row of hers.
    carol = await t.world.user(CAROL_GITHUB_ID, CAROL_LOGIN)
    await t.world.sync(carol, i4242={REPO_A: "admin"}, i5151={REPO_C: "admin"})

    first = await _give(t, carol, t.repo_a)
    second = await _give(t, carol, t.repo_c)

    assert first is not None and second is not None
    here = await _installation_row_id(t, INSTALLATION_ID)
    there = await _installation_row_id(t, OTHER_INSTALLATION_ID)
    assert {row.repository_id: row.installation_id for row in await _rows(t)} == {
        t.repo_a: here,
        t.repo_c: there,
    }
    assert await _active(t, t.repo_a) == first
    assert await _active(t, t.repo_c) == second


async def test_a_consent_left_over_from_another_installation_is_replaced(
    t: TwoTenants,
) -> None:
    """A state no handler leaves behind, built by hand: the repository is
    in another installation, and the old consent was never ended. The new
    owner's consent ends it and stands on its own."""
    old = await _give(t)
    assert old is not None
    there = await _installation_row_id(t, OTHER_INSTALLATION_ID)
    await t.world.execute(
        "UPDATE repositories SET installation_id = :there WHERE id = :repo",
        there=there,
        repo=t.repo_a,
    )
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.bob, i5151={REPO_A: "admin", REPO_C: "write"})

    new = await _give(t, t.bob, t.repo_a)

    assert new is not None and new.consent_id != old.consent_id
    assert new.granted_by_user_id == t.bob.user_id
    first, second = await _rows(t)
    assert (first.revoke_reason, first.revoked_by_user_id) == (
        "repository_moved",
        None,
    )
    assert (second.installation_id, second.revoked_at) == (there, None)
    assert await _active(t) == new


# --- Asking --------------------------------------------------------------------------


async def test_whoever_may_see_the_repository_may_ask(t: TwoTenants) -> None:
    given = await _give(t)

    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_a, Permission.READ
        )
        assert (
            await consents.active_consent_for_grant(session, grant, current_version=V1)
            == given
        )
        # For the text that is shown: a consent for another is none.
        assert (
            await consents.active_consent_for_grant(session, grant, current_version=V2)
            is None
        )
    async with t.world.factory() as session, session.begin():
        other = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_b, Permission.READ
        )
        assert (
            await consents.active_consent_for_grant(session, other, current_version=V1)
            is None
        )


class _AlmostSystem(SystemContext):
    """A subclass must not pass for the system."""


@pytest.mark.parametrize(
    "ctx",
    [UserContext(1), _AlmostSystem("looks_like_it"), None, 1, "system"],
    ids=["user", "subclass", "nothing", "number", "text"],
)
async def test_the_system_functions_take_only_the_system(
    t: TwoTenants, ctx: Any
) -> None:
    await _give(t)
    installation_id = await _installation_row_id(t, INSTALLATION_ID)

    async with t.world.factory() as session, session.begin():
        with pytest.raises(TypeError, match="a SystemContext is required"):
            await consents.active_consent_for_repository(
                session, ctx, t.repo_a, current_version=V1
            )
        with pytest.raises(TypeError, match="a SystemContext is required"):
            await consents.end_invalid_consents(
                session, ctx, installation_id, now=t.world.clock()
            )
        with pytest.raises(TypeError, match="a SystemContext is required"):
            await consents.end_consents_given_until(
                session, ctx, installation_id, t.world.clock(), now=t.world.clock()
            )
        with pytest.raises(TypeError, match="a SystemContext is required"):
            await consents.end_consents_of_repositories_seen_elsewhere(
                session,
                ctx,
                installation_id,
                [REPO_A],
                seen_at=t.world.clock(),
                now=t.world.clock(),
            )

    assert await _active(t) is not None


async def test_a_grant_is_not_the_system(t: TwoTenants) -> None:
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_a, Permission.ADMIN
        )
        assert type(grant) is RepoGrant
        not_the_system: Any = grant
        with pytest.raises(TypeError, match="a SystemContext is required"):
            await consents.active_consent_for_repository(
                session, not_the_system, t.repo_c, current_version=V1
            )


# --- When a consent counts ------------------------------------------------------------

_BREAKS = {
    "revoked": (
        "UPDATE repo_consents SET revoked_at = granted_at + interval '1 hour', "
        "revoke_reason = 'superseded'"
    ),
    "removed": "UPDATE repositories SET removed_at = now() WHERE id = :repo",
    "moved": (
        "UPDATE repositories SET installation_id = (SELECT id FROM installations "
        "WHERE github_installation_id = 5151) WHERE id = :repo"
    ),
    "suspended": (
        "UPDATE installations SET suspended_at = now() "
        "WHERE github_installation_id = 4242"
    ),
    "uninstalled": (
        "UPDATE installations SET uninstalled_at = now() "
        "WHERE github_installation_id = 4242"
    ),
}


@pytest.mark.parametrize("what", sorted(_BREAKS))
async def test_a_consent_counts_only_while_everything_holds(
    t: TwoTenants, what: str
) -> None:
    # Changed directly in the database, past every handler: the question
    # itself must say no, whoever forgot to end the consent.
    await _give(t)
    assert await _active(t) is not None

    statement = _BREAKS[what]
    values = {"repo": t.repo_a} if ":repo" in statement else {}
    await t.world.execute(statement, **values)

    assert await _active(t) is None


async def test_a_consent_for_another_text_does_not_count(t: TwoTenants) -> None:
    await _give(t)

    # CONSENT_TEXT_VERSION was changed to v2: every repository is off
    # again, without a single row being touched.
    assert await _active(t, version=V2) is None
    assert await _active(t, version="v10") is None
    assert await _active(t, version=V1) is not None
    (row,) = await _rows(t)
    assert row.revoked_at is None


# --- A new text -----------------------------------------------------------------------


async def test_accepting_a_new_text_replaces_the_old_consent(t: TwoTenants) -> None:
    old = await _give(t)
    assert old is not None
    t.world.clock.advance(minutes=20)
    await put_text_into_force(t.world.factory, V2)

    new = await _give(t, version=V2)

    assert new is not None and new.consent_id != old.consent_id
    assert new.consent_text_version == V2
    first, second = await _rows(t)
    assert (first.revoked_at, first.revoke_reason) == (t.world.clock(), "superseded")
    # Nobody withdrew it: no user is named.
    assert first.revoked_by_user_id is None
    assert second.revoked_at is None
    assert await _active(t, version=V2) == new


async def test_going_back_to_an_older_text_restores_nothing(t: TwoTenants) -> None:
    await _give(t)
    await put_text_into_force(t.world.factory, V2)
    renewed = await _give(t, version=V2)

    # The setting is turned back to v1. The v1 consent was ended when v2
    # was accepted, and ended is final; the v2 consent is for another text.
    assert await _active(t, version=V1) is None
    # Texts only move forward: the old one cannot be consented to again,
    # and trying does not touch the consent for the new one.
    with pytest.raises(TextNotInForceError):
        await _give(t, version=V1)
    assert [row.revoke_reason for row in await _rows(t)] == ["superseded", None]
    assert await _active(t, version=V2) == renewed


# --- Withdrawing ----------------------------------------------------------------------


async def test_withdrawing_ends_the_consent_at_once(t: TwoTenants) -> None:
    await _give(t)
    t.world.clock.advance(minutes=30)

    assert await _withdraw(t) is True

    assert await _active(t) is None
    (row,) = await _rows(t)
    assert row.revoked_at == t.world.clock()
    assert row.revoked_by_user_id == t.alice.user_id
    assert row.revoke_reason == "user"
    # What was agreed, by whom and when stays on record.
    assert row.granted_by_user_id == t.alice.user_id
    assert row.granted_at == t.world.clock() - timedelta(minutes=30)


async def test_withdrawing_touches_one_repository_only(t: TwoTenants) -> None:
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: "admin"})
    await t.world.sync(t.bob, i5151={REPO_C: "admin"})
    await _give(t, t.alice, t.repo_a)
    neighbour = await _give(t, t.alice, t.repo_b)
    other_tenant = await _give(t, t.bob, t.repo_c)

    assert await _withdraw(t, t.alice, t.repo_a) is True

    assert await _active(t, t.repo_a) is None
    assert await _active(t, t.repo_b) == neighbour
    assert await _active(t, t.repo_c) == other_tenant
    assert sorted(
        (row.repository_id, row.revoke_reason) for row in await _rows(t)
    ) == sorted([(t.repo_a, "user"), (t.repo_b, None), (t.repo_c, None)])


async def test_withdrawing_what_is_not_there_changes_nothing(t: TwoTenants) -> None:
    assert await _withdraw(t) is False

    await _give(t)
    assert await _withdraw(t) is True
    before = [(r.id, r.revoked_at, r.revoke_reason) for r in await _rows(t)]
    t.world.clock.advance(minutes=5)

    assert await _withdraw(t) is False
    assert [(r.id, r.revoked_at, r.revoke_reason) for r in await _rows(t)] == before


async def test_any_administrator_may_withdraw(t: TwoTenants) -> None:
    carol = await _carol(t)
    await _give(t)

    assert await _withdraw(t, carol) is True

    (row,) = await _rows(t)
    assert row.granted_by_user_id == t.alice.user_id
    assert row.revoked_by_user_id == carol.user_id


async def test_a_consent_for_an_older_text_can_still_be_withdrawn(
    t: TwoTenants,
) -> None:
    await _give(t)

    # The text moved on to v2 and nobody accepted it yet. The old consent
    # counts for nothing, and can be withdrawn all the same.
    assert await _active(t, version=V2) is None
    assert await _withdraw(t) is True
    (row,) = await _rows(t)
    assert row.revoke_reason == "user"


async def test_after_a_withdrawal_consent_is_a_new_record(t: TwoTenants) -> None:
    first = await _give(t)
    await _withdraw(t)
    t.world.clock.advance(minutes=1)

    second = await _give(t)

    assert first is not None and second is not None
    assert second.consent_id != first.consent_id
    old, new = await _rows(t)
    assert old.revoke_reason == "user"
    assert new.revoked_at is None
    assert await _active(t) == second


async def test_an_end_is_never_dated_before_the_beginning(t: TwoTenants) -> None:
    # Two servers, two clocks: the one that withdraws is a minute behind.
    given = await _give(t)
    assert given is not None
    t.world.clock.advance(minutes=-1)

    assert await _withdraw(t) is True

    (row,) = await _rows(t)
    assert row.revoked_at == given.granted_at


# --- Installation events end consents, for good ---------------------------------------


async def test_removing_the_repository_ends_its_consent(t: TwoTenants) -> None:
    await _give(t)
    t.world.clock.advance(minutes=3)

    await _remove(t, REPO_A)

    assert await _active(t) is None
    (row,) = await _rows(t)
    assert (row.revoked_at, row.revoke_reason) == (
        t.world.clock(),
        "repository_removed",
    )
    assert row.revoked_by_user_id is None


async def test_a_repository_that_comes_back_has_no_consent(t: TwoTenants) -> None:
    await _give(t)
    await _remove(t, REPO_A)

    await _add(t, REPO_A, minute=6)
    await _resync(t)

    # Alice is its administrator again, and sees it; the consent is gone.
    assert await _active(t) is None
    (row,) = await _rows(t)
    assert row.revoke_reason == "repository_removed"
    # She can give it again, as a new record.
    again = await _give(t)
    assert again is not None and again.consent_id != row.id
    assert len(await _rows(t)) == 2


async def test_a_transfer_ends_the_consent(t: TwoTenants) -> None:
    await _give(t)

    # 701 turns up in the other installation: it changed owner.
    await _add(t, REPO_A, minute=5, installation_id=OTHER_INSTALLATION_ID)

    assert await _active(t) is None
    (row,) = await _rows(t)
    assert row.revoke_reason == "repository_moved"
    assert row.revoked_by_user_id is None
    # The record still says under which installation it was given.
    assert row.installation_id == await _installation_row_id(t, INSTALLATION_ID)


async def test_a_repository_that_is_transferred_back_has_no_consent(
    t: TwoTenants,
) -> None:
    await _give(t)
    await _add(t, REPO_A, minute=5, installation_id=OTHER_INSTALLATION_ID)

    await _add(t, REPO_A, minute=6)
    await _resync(t)

    # Same repository, same installation, same administrator as on the
    # day of the consent. It still does not count.
    assert await _active(t) is None
    assert [row.revoke_reason for row in await _rows(t)] == ["repository_moved"]


async def test_uninstalling_ends_every_consent_of_the_installation(
    t: TwoTenants,
) -> None:
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: "admin"})
    await t.world.sync(t.bob, i5151={REPO_C: "admin"})
    await _give(t, t.alice, t.repo_a)
    await _give(t, t.alice, t.repo_b)
    await _give(t, t.bob, t.repo_c)

    await _installation(t, "deleted", 9)

    assert await _active(t, t.repo_a) is None
    assert await _active(t, t.repo_b) is None
    # The other tenant's consent is not touched.
    assert await _active(t, t.repo_c) is not None
    reasons = {row.repository_id: row.revoke_reason for row in await _rows(t)}
    assert reasons == {
        t.repo_a: "installation_ended",
        t.repo_b: "installation_ended",
        t.repo_c: None,
    }


async def test_installing_again_restores_nothing(t: TwoTenants) -> None:
    await _give(t)
    await _installation(t, "deleted", 9)

    # GitHub gives a new installation a new id; the repository arrives
    # under it.
    await t.world.events().on_installation(
        envelope("installation", "created", at(12), installation_id=6262),
        installation_payload("created", at(12), (REPO_A,), installation_id=6262),
    )
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.alice, i6262={REPO_A: "admin"})

    assert await _active(t) is None
    (row,) = await _rows(t)
    assert row.revoke_reason == "installation_ended"
    assert (await _give(t)) is not None


async def test_a_suspension_ends_every_consent_of_the_installation(
    t: TwoTenants,
) -> None:
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: "admin"})
    await t.world.sync(t.bob, i5151={REPO_C: "admin"})
    await _give(t, t.alice, t.repo_a)
    await _give(t, t.alice, t.repo_b)
    other_tenant = await _give(t, t.bob, t.repo_c)
    t.world.clock.advance(minutes=3)

    await _installation(t, "suspend", 9, suspended=True)

    assert await _active(t, t.repo_a) is None
    assert await _active(t, t.repo_b) is None
    # The other tenant's installation was not suspended.
    assert await _active(t, t.repo_c) == other_tenant
    ended = {row.repository_id: row for row in await _rows(t)}
    for repository_id in (t.repo_a, t.repo_b):
        row = ended[repository_id]
        # Revoked, not paused: a time, a reason, and no user (nobody
        # withdrew it).
        assert row.revoked_at == t.world.clock()
        assert row.revoke_reason == "installation_suspended"
        assert row.revoked_by_user_id is None
    assert ended[t.repo_c].revoked_at is None


async def test_lifting_the_suspension_restores_nothing(t: TwoTenants) -> None:
    await _give(t)
    await _installation(t, "suspend", 9, suspended=True)
    (before,) = await _rows(t)

    await _installation(t, "unsuspend", 10)
    await _resync(t)

    # The installation is back, Alice administers the repository again
    # and sees it. The consent stays ended, exactly as it was.
    assert await t.world.repositories().get_for(t.alice, t.repo_a) is not None
    assert await _active(t) is None
    (after,) = await _rows(t)
    assert (after.id, after.revoked_at, after.revoke_reason) == (
        before.id,
        before.revoked_at,
        "installation_suspended",
    )


async def test_after_a_suspension_only_a_new_consent_counts(t: TwoTenants) -> None:
    old = await _give(t)
    await _installation(t, "suspend", 9, suspended=True)
    await _installation(t, "unsuspend", 10)
    await _resync(t)

    new = await _give(t)

    # A fresh, explicit consent of an administrator: a new record beside
    # the old one.
    assert old is not None and new is not None
    assert new.consent_id != old.consent_id
    assert new.granted_at == t.world.clock()
    assert [row.revoke_reason for row in await _rows(t)] == [
        "installation_suspended",
        None,
    ]
    assert await _active(t) == new


async def test_nobody_consents_while_the_app_is_suspended(t: TwoTenants) -> None:
    await _installation(t, "suspend", 9, suspended=True)

    # Suspended: nobody has access through the installation, so nobody
    # gets a grant, so nobody can consent. Not even after a sync.
    with pytest.raises(NotFoundError):
        await _give(t)
    await _resync(t)
    with pytest.raises(NotFoundError):
        await _give(t)

    assert await _rows(t) == []


async def test_suspending_twice_and_lifting_twice_changes_nothing_more(
    t: TwoTenants,
) -> None:
    await _give(t)
    await _installation(t, "suspend", 9, suspended=True)
    (before,) = await _rows(t)
    t.world.clock.advance(minutes=2)

    # The same events again, as new deliveries, in any order.
    await _installation(t, "suspend", 9, suspended=True)
    await _installation(t, "unsuspend", 10)
    await _installation(t, "unsuspend", 10)
    await _installation(t, "suspend", 9, suspended=True)

    (after,) = await _rows(t)
    assert (after.revoked_at, after.revoke_reason) == (
        before.revoked_at,
        "installation_suspended",
    )
    assert await _active(t) is None


async def test_a_suspension_that_arrives_after_its_own_lifting_still_ends(
    t: TwoTenants,
) -> None:
    """Deliveries can overtake each other: the "unsuspend" is processed
    first, the "suspend" that came before it arrives late. The installation
    was never seen suspended, and the consent from before must go all the
    same. A consent given after the suspension was lifted stays."""
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: "admin"})
    before = await _give(t, t.alice, t.repo_a)
    t.world.clock.advance(minutes=5)
    # GitHub's clock says minute 10; we received it now.
    await _installation(t, "unsuspend", 10, received=t.world.clock())
    t.world.clock.advance(minutes=5)
    after = await _give(t, t.alice, t.repo_b)
    # The "unsuspend" alone proves the suspension.
    assert before is not None and await _active(t, t.repo_a) is None
    t.world.clock.advance(minutes=5)

    # GitHub's clock says minute 9: older than the "unsuspend".
    await _installation(t, "suspend", 9, suspended=True, received=t.world.clock())

    assert await _active(t, t.repo_a) is None
    assert await _active(t, t.repo_b) == after
    reasons = {row.repository_id: row.revoke_reason for row in await _rows(t)}
    assert reasons == {t.repo_a: "installation_suspended", t.repo_b: None}
    # The late event did not suspend the installation: access is intact.
    assert await t.world.repositories().get_for(t.alice, t.repo_b) is not None


async def test_a_late_suspension_ends_nothing_of_another_installation(
    t: TwoTenants,
) -> None:
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.bob, i5151={REPO_C: "admin"})
    given = await _give(t, t.bob, t.repo_c)
    t.world.clock.advance(minutes=5)
    await _installation(t, "unsuspend", 10, received=t.world.clock())
    t.world.clock.advance(minutes=5)

    await _installation(t, "suspend", 9, suspended=True, received=t.world.clock())

    assert await _active(t, t.repo_c) == given


async def test_the_limit_of_a_late_suspension_includes_its_own_moment(
    t: TwoTenants,
) -> None:
    await _give(t)
    here = await _installation_row_id(t, INSTALLATION_ID)
    given_at = t.world.clock()

    async with t.world.factory() as session, session.begin():
        ended = await consents.end_consents_given_until(
            session, TEST, here, given_at - timedelta(seconds=1), now=given_at
        )
    # Given AFTER the limit: stays.
    assert ended == 0
    assert await _active(t) is not None

    async with t.world.factory() as session, session.begin():
        ended = await consents.end_consents_given_until(
            session, TEST, here, given_at, now=given_at
        )
    # Given AT the limit: ends (when in doubt, the consent goes).
    assert ended == 1
    (row,) = await _rows(t)
    assert row.revoke_reason == "installation_suspended"
    assert row.revoked_by_user_id is None


async def test_a_late_suspension_of_an_uninstalled_app_does_nothing_more(
    t: TwoTenants,
) -> None:
    await _give(t)
    await _installation(t, "unsuspend", 10)
    await _installation(t, "deleted", 11)
    (before,) = await _rows(t)

    await _installation(t, "suspend", 9, suspended=True)

    (after,) = await _rows(t)
    assert (after.revoked_at, after.revoke_reason) == (
        before.revoked_at,
        "installation_ended",
    )


async def test_a_suspension_of_an_app_that_was_never_suspended_and_is_gone(
    t: TwoTenants,
) -> None:
    # Uninstalled, and no suspension was ever recorded: a "suspend" that
    # still arrives has no moment to measure against and nothing to end.
    await _give(t)
    await _installation(t, "deleted", 11)

    await _installation(t, "suspend", 12, suspended=True)

    (row,) = await _rows(t)
    assert row.revoke_reason == "installation_ended"


async def test_events_about_others_leave_a_consent_alone(t: TwoTenants) -> None:
    given = await _give(t)

    await _remove(t, REPO_B, minute=5)
    await _add(t, 801, minute=6)
    await _installation(t, "deleted", 7, installation_id=OTHER_INSTALLATION_ID)

    assert await _active(t) == given
    (row,) = await _rows(t)
    assert row.revoked_at is None


async def test_an_event_that_arrives_too_late_ends_nothing(t: TwoTenants) -> None:
    # Removed and added again BEFORE the consent; the "removed" delivery
    # is repeated afterwards. It is older than what is stored and changes
    # nothing, so the consent stays.
    await _remove(t, REPO_A, minute=2)
    await _add(t, REPO_A, minute=3)
    await _resync(t)
    given = await _give(t)

    await _remove(t, REPO_A, minute=2)

    assert await _active(t) == given


async def test_a_removal_that_arrives_after_the_return_still_ends(
    t: TwoTenants,
) -> None:
    """The "added" that brought the repositories back is processed first,
    the "removed" that came before it arrives late. They were never seen
    removed, and the consents from before must go all the same: at once,
    without waiting for the "removed", also for a repository (801) whose
    "removed" never comes. A consent given after the return stays."""
    everything = {REPO_A: "admin", REPO_B: "admin", 801: "admin"}
    await _add(t, 801, minute=2)
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.alice, i4242=everything)
    unnamed = await _repository_row_id(t, 801)
    await _give(t, t.alice, t.repo_a)
    await _give(t, t.alice, unnamed)
    t.world.clock.advance(minutes=5)
    # GitHub's clock says minute 10; we received it now.
    await _add(t, REPO_A, REPO_B, 801, minute=10, received=t.world.clock())
    t.world.clock.advance(minutes=5)
    after = await _give(t, t.alice, t.repo_b)
    assert await _active(t, t.repo_a) is None
    assert await _active(t, unnamed) is None
    t.world.clock.advance(minutes=5)

    # GitHub's clock says minute 9: older than the "added".
    await _remove(t, REPO_A, REPO_B, minute=9, received=t.world.clock())

    assert await _active(t, t.repo_a) is None
    assert await _active(t, t.repo_b) == after
    reasons = {row.repository_id: row.revoke_reason for row in await _rows(t)}
    assert reasons == {
        t.repo_a: "repository_removed",
        t.repo_b: None,
        unnamed: "repository_removed",
    }
    # The late event removed nothing: access is intact.
    assert await t.world.repositories().get_for(t.alice, t.repo_a) is not None


async def test_a_consent_given_at_the_very_moment_of_the_return_ends(
    t: TwoTenants,
) -> None:
    await _give(t)
    await _add(t, REPO_A, minute=10, received=t.world.clock())

    # When in doubt, the consent goes.
    await _remove(t, REPO_A, minute=9, received=t.world.clock())

    (row,) = await _rows(t)
    assert row.revoke_reason == "repository_removed"
    assert row.revoked_by_user_id is None


async def test_a_late_removal_ends_only_what_was_agreed_before_it_elsewhere(
    t: TwoTenants,
) -> None:
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.bob, i5151={REPO_C: "admin"})
    await _add(
        t,
        REPO_C,
        minute=10,
        installation_id=OTHER_INSTALLATION_ID,
        received=t.world.clock(),
    )
    t.world.clock.advance(minutes=1)
    given = await _give(t, t.bob, t.repo_c)

    # Installation 4242 says that a repository of 5151 left it. Received
    # before the consent (and processed only now): the consent stays.
    before = t.world.clock() - timedelta(seconds=1)
    await _remove(t, REPO_C, minute=9, received=before)
    assert await _active(t, t.repo_c) == given

    # Received after it: proof that the repository was not here all along.
    await _remove(t, REPO_C, minute=9, received=t.world.clock())
    assert await _active(t, t.repo_c) is None


async def test_ending_is_counted_once_and_logged_without_names(
    t: TwoTenants,
) -> None:
    await _give(t)
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    await _remove(t, REPO_A, minute=5)
    # The same event again, as a new delivery.
    await _remove(t, REPO_A, minute=5)

    lines = [
        json.loads(line)
        for line in buffer.getvalue().splitlines()
        if '"installation_sync"' in line
    ]
    assert [line["consents_ended"] for line in lines] == [1, 0]
    logged = buffer.getvalue()
    assert LOGIN_MARKER not in logged
    assert REPO_NAME_MARKER not in logged
    assert len(await _rows(t)) == 1


async def test_the_sweep_ends_what_a_handler_left_behind(t: TwoTenants) -> None:
    """Whatever put the database into this state: the next event of either
    installation ends a consent that names another installation than the
    repository has today."""
    await _give(t)
    here = await _installation_row_id(t, INSTALLATION_ID)
    there = await _installation_row_id(t, OTHER_INSTALLATION_ID)
    await t.world.execute(
        "UPDATE repositories SET installation_id = :there WHERE id = :repo",
        there=there,
        repo=t.repo_a,
    )

    for installation_id, expected in ((here, 1), (there, 0)):
        async with t.world.factory() as session, session.begin():
            ended = await consents.end_invalid_consents(
                session, TEST, installation_id, now=t.world.clock()
            )
        assert ended == expected

    (row,) = await _rows(t)
    assert row.revoke_reason == "repository_moved"


async def test_the_sweep_does_not_rely_on_repositories_being_marked(
    t: TwoTenants,
) -> None:
    # The uninstall handler marks every repository as removed as well. If
    # that ever stops, an uninstalled installation alone must be enough.
    await _give(t)
    here = await _installation_row_id(t, INSTALLATION_ID)
    await t.world.execute(
        "UPDATE installations SET uninstalled_at = now() WHERE id = :here", here=here
    )

    async with t.world.factory() as session, session.begin():
        ended = await consents.end_invalid_consents(
            session, TEST, here, now=t.world.clock()
        )

    assert ended == 1
    (row,) = await _rows(t)
    assert row.revoke_reason == "installation_ended"


async def test_the_sweep_looks_at_its_own_installation_only(t: TwoTenants) -> None:
    await _give(t)
    there = await _installation_row_id(t, OTHER_INSTALLATION_ID)
    await t.world.execute(
        "UPDATE repositories SET removed_at = now() WHERE id = :repo", repo=t.repo_a
    )

    async with t.world.factory() as session, session.begin():
        assert (
            await consents.end_invalid_consents(
                session, TEST, there, now=t.world.clock()
            )
            == 0
        )

    # Not ended by the other installation's event; and it does not count
    # either way.
    (row,) = await _rows(t)
    assert row.revoked_at is None
    assert await _active(t) is None


# --- What the database itself refuses -------------------------------------------------


async def _refused(
    t: TwoTenants, statement: str, error: type[Exception], match: str
) -> None:
    """The database itself says no, and names the rule."""
    async with t.world.factory() as session:
        with pytest.raises(error, match=match):
            async with session.begin():
                await session.execute(text(statement))


def _update(*changes: str) -> str:
    """An UPDATE of every consent row. The pieces are fixed texts of this
    file; nothing a user typed gets in here."""
    return "UPDATE repo_consents SET " + ", ".join(changes)  # noqa: S608


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM repo_consents",
        "DELETE FROM repo_consents WHERE revoked_at IS NULL",
    ],
)
async def test_a_consent_record_is_never_deleted(t: TwoTenants, statement: str) -> None:
    await _give(t)

    await _refused(t, statement, DBAPIError, "a consent record is never deleted")

    assert len(await _rows(t)) == 1
    # Not when it is over either.
    await _withdraw(t)
    await _refused(
        t, "DELETE FROM repo_consents", DBAPIError, "a consent record is never deleted"
    )
    assert len(await _rows(t)) == 1


@pytest.mark.parametrize(
    "change",
    [
        "granted_at = granted_at - interval '1 year'",
        "consent_text_version = 'v2'",
        "granted_by_user_id = (SELECT max(id) FROM users)",
        "granted_by_github_user_id = 1",
        "repository_id = (SELECT max(id) FROM repositories)",
        "installation_id = (SELECT max(id) FROM installations)",
        # The row is touched without recording a revocation.
        "revoke_reason = NULL",
    ],
)
async def test_what_was_agreed_cannot_be_rewritten(t: TwoTenants, change: str) -> None:
    await _give(t)
    before = [(r.repository_id, r.granted_at) for r in await _rows(t)]

    await _refused(t, _update(change), DBAPIError, "only a revocation can be recorded")
    # Not even together with a revocation.
    if "revoke_reason" not in change:
        await _refused(
            t,
            _update(
                change,
                "revoked_at = granted_at + interval '1 day'",
                "revoke_reason = 'superseded'",
            ),
            DBAPIError,
            "only a revocation can be recorded",
        )

    assert [(r.repository_id, r.granted_at) for r in await _rows(t)] == before
    assert await _active(t) is not None


@pytest.mark.parametrize(
    "change",
    [
        # Bring it back to life.
        "revoked_at = NULL, revoked_by_user_id = NULL, revoke_reason = NULL",
        "revoked_at = revoked_at + interval '1 day'",
        "revoke_reason = 'superseded', revoked_by_user_id = NULL",
        "revoked_by_user_id = (SELECT min(id) FROM users)",
        "granted_at = granted_at",
    ],
)
async def test_an_ended_consent_cannot_be_changed_or_revived(
    t: TwoTenants, change: str
) -> None:
    await _give(t)
    await _withdraw(t)
    (before,) = await _rows(t)

    await _refused(
        t, _update(change), DBAPIError, "a revoked consent cannot be changed"
    )

    (after,) = await _rows(t)
    assert (after.revoked_at, after.revoked_by_user_id, after.revoke_reason) == (
        before.revoked_at,
        before.revoked_by_user_id,
        "user",
    )
    assert await _active(t) is None


@pytest.mark.parametrize(
    ("change", "rule"),
    [
        ("revoked_at = granted_at + interval '1 day'", "revocation_is_complete"),
        (
            "revoked_at = granted_at + interval '1 day', revoke_reason = 'because'",
            "revoke_reason_known",
        ),
        (
            "revoked_at = granted_at - interval '1 second', "
            "revoke_reason = 'superseded'",
            "revoked_after_granted",
        ),
        (
            "revoked_at = granted_at + interval '1 day', revoke_reason = 'user'",
            "only_a_withdrawal_names_a_user",
        ),
        (
            "revoked_at = granted_at + interval '1 day', revoke_reason = 'superseded', "
            "revoked_by_user_id = (SELECT min(id) FROM users)",
            "only_a_withdrawal_names_a_user",
        ),
    ],
)
async def test_a_revocation_is_recorded_completely_or_not_at_all(
    t: TwoTenants, change: str, rule: str
) -> None:
    await _give(t)

    await _refused(t, _update(change), IntegrityError, rule)

    assert await _active(t) is not None


def _insert(**overrides: str) -> str:
    values = {
        "repository_id": "(SELECT min(id) FROM repositories)",
        "installation_id": "(SELECT min(id) FROM installations)",
        "granted_by_user_id": "(SELECT min(id) FROM users)",
        "granted_by_github_user_id": "31337",
        "consent_text_version": "'v1'",
        "granted_at": "now()",
        **overrides,
    }
    # Fixed texts of this file; nothing a user typed gets in here.
    columns, written = ", ".join(values), ", ".join(values.values())
    return f"INSERT INTO repo_consents ({columns}) VALUES ({written})"  # noqa: S608


@pytest.mark.parametrize(
    "version", ["", "1", "v0", "v01", "V1", "v1 ", "latest", "v12345", "v1;--"]
)
async def test_a_version_must_look_like_a_version(t: TwoTenants, version: str) -> None:
    await _refused(
        t,
        _insert(consent_text_version=f"'{version}'"),
        DBAPIError,
        "version_looks_like_a_version|value too long",
    )

    assert await _rows(t) == []


async def test_a_repository_has_at_most_one_open_consent(t: TwoTenants) -> None:
    await _give(t)

    await _refused(
        t,
        _insert(repository_id=str(t.repo_a), consent_text_version="'v2'"),
        IntegrityError,
        "uq_repo_consents_unrevoked_repository",
    )

    # Ended ones may pile up; that is the history. (A moment later: a
    # consent asked for at the instant of the withdrawal is refused.)
    await _withdraw(t)
    t.world.clock.advance(seconds=1)
    await _give(t)
    await _withdraw(t)
    assert len(await _rows(t)) == 2


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM repositories WHERE id = :repo",
        "DELETE FROM users WHERE id = :user",
        "DELETE FROM installations WHERE github_installation_id = 4242",
    ],
    ids=["repository", "user", "installation"],
)
async def test_what_a_consent_points_at_cannot_be_deleted(
    t: TwoTenants, statement: str
) -> None:
    # Otherwise deleting the repository would delete the proof with it.
    await _give(t)
    await _withdraw(t)
    statement = statement.replace(":repo", str(t.repo_a)).replace(
        ":user", str(t.alice.user_id)
    )

    await _refused(t, statement, IntegrityError, "repo_consents|repositories")

    assert len(await _rows(t)) == 1


# --- Races: sessions that really commit -----------------------------------------------


async def _is_waiting(task: "asyncio.Task[Any]", seconds: float = 0.6) -> bool:
    """True if the task has not finished after ``seconds``."""
    _, pending = await asyncio.wait({task}, timeout=seconds)
    return bool(pending)


async def test_two_administrators_at_the_same_moment_give_one_consent(
    live: TwoTenants,
) -> None:
    carol = await _carol(live)

    results = await asyncio.wait_for(
        asyncio.gather(*[_give(live, user) for user in (live.alice, carol) * 3]),
        timeout=30,
    )

    (row,) = await _rows(live)
    assert {result.consent_id for result in results if result} == {row.id}
    assert all(result is not None for result in results)


async def test_the_second_waits_for_the_first_and_finds_its_record(
    live: TwoTenants,
) -> None:
    carol = await _carol(live)

    proof = await _proof(live)
    async with live.world.factory() as session, session.begin():
        grant = await live.world.authorizer().require_repo_access(
            session, live.alice, live.repo_a, Permission.ADMIN
        )
        first = await consents.record_consent(
            session, grant, version=V1, proof=proof, now=live.world.clock()
        )
        # Not committed yet. Carol's insert meets Alice's on the index.
        second = asyncio.create_task(_give(live, carol))
        try:
            assert await _is_waiting(second)
        except BaseException:
            second.cancel()
            raise

    assert await asyncio.wait_for(second, timeout=10) == first
    assert len(await _rows(live)) == 1


_HELD_BY_AN_EVENT = {
    "repository": "UPDATE repositories SET updated_at = now() WHERE id = :repo",
    "installation": (
        "SELECT id FROM installations WHERE github_installation_id = 4242 FOR UPDATE"
    ),
}


@pytest.mark.parametrize("held", sorted(_HELD_BY_AN_EVENT))
async def test_consent_is_refused_while_an_event_changes_the_repository(
    live: TwoTenants, held: str
) -> None:
    statement = _HELD_BY_AN_EVENT[held]

    async with live.world.factory() as session, session.begin():
        # What an installation event holds while it runs.
        await session.execute(
            text(statement), {"repo": live.repo_a} if ":repo" in statement else {}
        )

        # It is refused at once: waiting here could never end, because
        # the event waits for the lock of Alice's own request.
        with pytest.raises(ConsentBusyError):
            await asyncio.wait_for(_give(live), timeout=5)

    assert await _rows(live) == []
    # A moment later, the same request goes through.
    assert await _give(live) is not None


async def _removal(t: TwoTenants) -> None:
    await _remove(t, REPO_A, minute=9)


async def _transfer(t: TwoTenants) -> None:
    await _add(t, REPO_A, minute=9, installation_id=OTHER_INSTALLATION_ID)


async def _uninstall(t: TwoTenants) -> None:
    await _installation(t, "deleted", 9)


async def _suspension(t: TwoTenants) -> None:
    await _installation(t, "suspend", 9, suspended=True)


@pytest.mark.parametrize(
    ("event", "reason"),
    [
        (_removal, "repository_removed"),
        (_transfer, "repository_moved"),
        (_uninstall, "installation_ended"),
        (_suspension, "installation_suspended"),
    ],
    ids=["removal", "transfer", "uninstall", "suspension"],
)
async def test_an_event_waits_for_a_consent_under_way_and_then_ends_it(
    live: TwoTenants, event: Any, reason: str
) -> None:
    """The race the lock is there for: consent and event at the same
    moment. No order of the two may leave a consent that counts, or one
    that would count again later."""
    proof = await _proof(live)
    async with live.world.factory() as session, session.begin():
        grant = await live.world.authorizer().require_repo_access(
            session, live.alice, live.repo_a, Permission.ADMIN
        )
        given = await consents.record_consent(
            session, grant, version=V1, proof=proof, now=live.world.clock()
        )
        assert given is not None
        change = asyncio.create_task(event(live))
        try:
            # The event needs rows the consent holds.
            assert await _is_waiting(change)
        except BaseException:
            change.cancel()
            raise

    # The consent is committed. The event goes on, sees it and ends it.
    await asyncio.wait_for(change, timeout=10)
    (row,) = await _rows(live)
    assert row.id == given.consent_id
    assert row.revoke_reason == reason
    assert await _active(live) is None


async def test_a_transfer_and_back_during_a_consent_leaves_nothing_that_counts(
    live: TwoTenants,
) -> None:
    # The worst case in one piece: consent, transfer away, transfer back.
    await _give(live)
    await _transfer(live)
    await _add(live, REPO_A, minute=10)
    await _resync(live)

    assert await _active(live) is None
    assert [row.revoke_reason for row in await _rows(live)] == ["repository_moved"]


async def test_withdrawing_and_an_event_at_the_same_moment_end_it_once(
    live: TwoTenants,
) -> None:
    await _give(live)

    await asyncio.wait_for(
        asyncio.gather(_withdraw(live), _removal(live), return_exceptions=True),
        timeout=30,
    )

    (row,) = await _rows(live)
    assert row.revoked_at is not None
    assert row.revoke_reason in {"user", "repository_removed"}
    assert await _active(live) is None


# --- How it is built ------------------------------------------------------------------


def test_the_time_is_given_not_read() -> None:
    # Every write takes `now` from its caller: one clock per request, and
    # tests that can set it.
    for function in (
        consents.record_consent,
        consents.withdraw_consent,
        consents.end_invalid_consents,
        consents.end_consents_given_until,
        consents.end_consents_of_repositories_seen_elsewhere,
    ):
        parameter = inspect.signature(function).parameters["now"]
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
        assert parameter.default is inspect.Parameter.empty
    assert "func.now()" not in inspect.getsource(consents)
