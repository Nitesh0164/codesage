"""Transfers and removals in every order of arrival (S2), and the sandbox
approval that ends with the same events (S5).

An event reaches us late, twice or never. Whatever the order: once the news
that the repository was away has arrived in any form, nothing agreed before
that counts.
"""

import itertools
from datetime import timedelta

import pytest
from sqlalchemy import text

from app.auth.permissions import Permission
from app.models import Repository
from app.repositories import consents
from app.repositories.consents import StaleProofError
from app.services.consents import RequestRecord
from support.accounts import SessionFactory
from support.authz import TwoTenants, two_tenants
from support.consent import proof_for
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
    repository_rows,
)

REQUEST = RequestRecord(
    method="DELETE", route="/api/v1/repos/{repo_id}/consent", request_id="request-0001"
)
HOME, AWAY = INSTALLATION_ID, OTHER_INSTALLATION_ID


@pytest.fixture
async def t(session_factory: SessionFactory) -> TwoTenants:
    world = await two_tenants(session_factory)
    world.world.clock.advance(minutes=1)
    return world


async def _agree(t: TwoTenants) -> None:
    """Consent, reviews and sandbox, all on for repository 701."""
    await t.world.consent().give(t.alice, t.repo_a, accepted_version="v1")
    t.world.clock.advance(seconds=1)
    await t.world.consent().enable_reviews(t.alice, t.repo_a)
    await t.world.execute(
        "UPDATE repositories SET sandbox_approved = true WHERE id = :id", id=t.repo_a
    )
    t.world.clock.advance(minutes=1)


async def _hear(
    t: TwoTenants, action: str, installation: int, minute: float, *repositories: int
) -> None:
    """GitHub did this at ``minute`` of its own clock; we hear of it now."""
    named = repositories or (REPO_A,)
    await t.world.events().on_installation_repositories(
        envelope(
            "installation_repositories",
            action,
            t.world.clock(),
            installation_id=installation,
        ),
        repositories_payload(
            action,
            at(minute),
            *named,
            installation_id=installation,
        ),
    )
    t.world.clock.advance(minutes=1)


async def _installation(
    t: TwoTenants,
    action: str,
    minute: float,
    *repositories: int,
    installation: int = HOME,
) -> None:
    await t.world.events().on_installation(
        envelope("installation", action, t.world.clock(), installation_id=installation),
        installation_payload(
            action,
            at(minute),
            repositories,
            installation_id=installation,
            suspended_at=at(minute) if action == "suspend" else None,
        ),
    )
    t.world.clock.advance(minutes=1)


async def _row(t: TwoTenants, repository: int = REPO_A) -> Repository:
    return (await repository_rows(t.world.factory))[repository]


async def _reason(t: TwoTenants) -> list[str | None]:
    async with t.world.factory() as session:
        rows = await session.execute(
            text("SELECT revoke_reason FROM repo_consents ORDER BY id")
        )
        return list(rows.scalars())


async def _everything_is_off(t: TwoTenants) -> None:
    row = await _row(t)
    assert None not in await _reason(t)
    assert (row.reviews_enabled, row.sandbox_approved) == (False, False)


# What GitHub did, in this order: 701 leaves 4242, joins 5151, leaves it and
# comes back. (Whether GitHub sends all four for a transfer is not known to
# us, so every selection of them is tried as well.)
_AWAY_AND_BACK = (
    ("removed", HOME, 50.0),
    ("added", AWAY, 51.0),
    ("removed", AWAY, 60.0),
    ("added", HOME, 61.0),
)
_ORDERS = [
    order
    for size in (1, 2, 3, 4)
    for chosen in itertools.combinations(_AWAY_AND_BACK, size)
    for order in itertools.permutations(chosen)
]


@pytest.mark.parametrize(
    "order",
    _ORDERS,
    ids=lambda order: "-".join(f"{a}{i}" for a, i, _ in order),
)
async def test_away_and_back_ends_everything_in_any_order_of_arrival(
    t: TwoTenants, order: tuple[tuple[str, int, float], ...]
) -> None:
    await _agree(t)
    assert await _reason(t) == [None]

    for action, installation, minute in order:
        await _hear(t, action, installation, minute)

    await _everything_is_off(t)


@pytest.mark.parametrize("action", ["added", "removed", "created", "deleted"])
@pytest.mark.parametrize("uninstalled", [False, True])
async def test_late_news_of_the_other_owner_ends_what_was_agreed_before_it(
    t: TwoTenants, action: str, uninstalled: bool
) -> None:
    await _hear(t, "added", HOME, 61)
    await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: "read"})
    await _agree(t)
    if uninstalled:
        await _installation(t, "deleted", 60, installation=AWAY)
    assert await _reason(t) == [None]

    if action in ("added", "removed"):
        await _hear(t, action, AWAY, 51)
    else:
        await _installation(t, action, 51, REPO_A, installation=AWAY)

    assert await _reason(t) == ["repository_moved"]
    await _everything_is_off(t)
    # The repository itself did not move.
    row, other = await _row(t), await _row(t, REPO_B)
    assert row.installation_id == other.installation_id and row.removed_at is None


async def test_what_was_agreed_after_the_news_stays(t: TwoTenants) -> None:
    received = t.world.clock()
    t.world.clock.advance(seconds=1)
    await _agree(t)
    # Received before the consent, processed after it (a retry).
    await t.world.events().on_installation_repositories(
        envelope("installation_repositories", "added", received, installation_id=AWAY),
        repositories_payload("added", at(-1), REPO_A, installation_id=AWAY),
    )

    assert await _reason(t) == [None]
    row = await _row(t)
    assert row.reviews_enabled is True
    # An approval has no date to compare: it ends when in doubt.
    assert row.sandbox_approved is False


async def test_news_about_other_repositories_ends_nothing(t: TwoTenants) -> None:
    await _agree(t)

    await _hear(t, "added", AWAY, 51, REPO_C)
    await _hear(t, "removed", HOME, 52, REPO_B)
    await _hear(t, "added", HOME, 53, REPO_B)
    await _installation(t, "new_permissions_accepted", 55)
    await _installation(t, "suspend", 56, installation=AWAY)

    row = await _row(t)
    assert await _reason(t) == [None]
    assert (row.reviews_enabled, row.sandbox_approved) == (True, True)


# --- A request that is under way while the news arrives ---


_NEWS = {
    "back": ("added", HOME, 61.0),
    "late news of the other owner": ("added", AWAY, -1.0),
    "the other owner lost it": ("removed", AWAY, -1.0),
}


@pytest.mark.parametrize("news", sorted(_NEWS))
async def test_an_answer_from_before_the_news_becomes_no_consent(
    t: TwoTenants, news: str
) -> None:
    """GitHub says "admin". Then we hear that the repository was away. There
    was no consent to end, and the answer is still from before."""
    action, installation, minute = _NEWS[news]
    proof = await proof_for(t.world.factory, t.alice, t.repo_a, t.world.clock())
    await _hear(t, action, installation, minute)
    t.world.clock.advance(minutes=-1)
    now = t.world.clock() + timedelta(seconds=5)

    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_a, Permission.ADMIN
        )
        with pytest.raises(StaleProofError, match="was away"):
            await consents.record_consent(
                session, grant, version="v1", proof=proof, now=now
            )

    assert await _reason(t) == []


async def test_an_answer_from_before_a_suspension_becomes_no_consent(
    t: TwoTenants,
) -> None:
    proof = await proof_for(t.world.factory, t.alice, t.repo_a, t.world.clock())
    await _installation(t, "suspend", 50)
    await _installation(t, "unsuspend", 51)
    await t.world.sync(t.alice, i4242={REPO_A: "admin", REPO_B: "read"})
    now = proof.asked_at + timedelta(seconds=30)

    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, t.alice, t.repo_a, Permission.ADMIN
        )
        with pytest.raises(StaleProofError, match="was away"):
            await consents.record_consent(
                session, grant, version="v1", proof=proof, now=now
            )


async def test_a_consent_that_slipped_in_with_an_older_time_does_not_count(
    t: TwoTenants,
) -> None:
    """Past every check of the code, straight into the table."""
    await _hear(t, "added", HOME, 61)
    await t.world.execute(
        "INSERT INTO repo_consents (repository_id, installation_id, "
        "granted_by_user_id, granted_by_github_user_id, consent_text_version, "
        "granted_at) SELECT r.id, r.installation_id, u.id, u.github_user_id, 'v1', "
        "r.agreements_void_until FROM repositories r, users u "
        "WHERE r.id = :repo AND u.id = :user",
        repo=t.repo_a,
        user=t.alice.user_id,
    )

    state = await t.world.consent().state_for(t.alice, t.repo_a)

    assert state.active is False


async def test_withdrawing_works_right_after_the_news(t: TwoTenants) -> None:
    await _agree(t)
    await t.world.execute(
        "UPDATE repositories SET agreements_void_until = :at",
        at=t.world.clock() + timedelta(hours=1),
    )

    await t.world.consent().withdraw(t.alice, t.repo_a, request=REQUEST)

    assert await _reason(t) == ["user"]


# --- The sandbox approval (S5) ----------------------------------------------------


async def test_a_suspension_ends_the_approval_for_good(t: TwoTenants) -> None:
    await _agree(t)
    await _installation(t, "suspend", 50)
    await _everything_is_off(t)
    await _installation(t, "unsuspend", 51)
    await _everything_is_off(t)


async def test_a_suspension_that_arrives_after_its_end_ends_it_too(
    t: TwoTenants,
) -> None:
    await _agree(t)
    await _installation(t, "unsuspend", 51)
    # Enough on its own: it proves the suspension, should we never hear of it.
    await _everything_is_off(t)
    await _agree(t)
    await _installation(t, "suspend", 50)
    # What was agreed since stays, but for the approval: it has no date.
    row = await _row(t)
    assert await _reason(t) == ["installation_suspended", None]
    assert (row.reviews_enabled, row.sandbox_approved) == (True, False)


async def test_a_removal_that_arrives_after_the_return_ends_the_approval(
    t: TwoTenants,
) -> None:
    await _hear(t, "added", HOME, 61)
    await _agree(t)
    await _hear(t, "removed", HOME, 60)
    row = await _row(t)
    assert (row.reviews_enabled, row.sandbox_approved) == (True, False)


async def test_an_uninstallation_ends_the_approval(t: TwoTenants) -> None:
    await _agree(t)
    await _installation(t, "deleted", 50)
    await _everything_is_off(t)


async def test_approvals_of_other_installations_stay(t: TwoTenants) -> None:
    await t.world.execute("UPDATE repositories SET sandbox_approved = true")
    await _installation(t, "suspend", 50)

    assert (await _row(t)).sandbox_approved is False
    assert (await _row(t, REPO_B)).sandbox_approved is False
    assert (await _row(t, REPO_C)).sandbox_approved is True
