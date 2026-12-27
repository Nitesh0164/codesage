"""The access sync against real PostgreSQL. GitHub is a stand-in.

What is tested here, in the order of the file:

- what a sync stores, and that it replaces a user's rows as a whole
- user isolation: one user's sync and rows never affect another's
- fail closed: old or unconfirmed access counts for nothing
- failures (GitHub down, rate limit, too large) keep what was there
- a rejected token ends access
- a sync that was overtaken stores nothing ("stale")
- who is due, and when
"""

import asyncio
import io
import json
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text

from app.core.logging import configure_logging
from app.github.errors import (
    GitHubUnavailableError,
    TokenRefreshRefusedError,
    UserRequestRefusedError,
    UserTokenRejectedError,
)
from app.repositories import repo_access as access_queries
from app.repositories import sessions as sessions_repo
from app.repositories import user_credentials
from app.repositories import users as user_queries
from app.services.access_sync import (
    DISPATCH_LIMIT,
    RATE_LIMIT_DEFAULT_WAIT,
    RETRY_AFTER_DEAD_END,
    RETRY_AFTER_FAILURE,
    AccessSyncOutcome,
    AccessSyncService,
)
from support.access import (
    INTERVAL,
    MAX_AGE,
    TEST,
    StubGitHub,
    StubOAuth,
    access_rows,
    both,
    install,
    installer,
    sign_in,
    sync_service,
    user_row,
    visible,
)
from support.accounts import (
    IDLE,
    MovingClock,
    SessionFactory,
    active_sessions,
    all_credentials,
    cipher,
)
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
from support.keys import DUMMY_OTHER_KEY
from support.oauth import GITHUB_USER_ID, LOGIN_NAME

OTHER_USER = 42424
REPO_D, REPO_E = 704, 705
THIRD_INSTALLATION_ID = 6161


@pytest.fixture
def clock() -> MovingClock:
    return MovingClock()


@pytest.fixture
def github() -> StubGitHub:
    return StubGitHub()


@pytest.fixture
def oauth() -> StubOAuth:
    return StubOAuth()


@pytest.fixture
def service(
    session_factory: SessionFactory,
    github: StubGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
) -> AccessSyncService:
    return sync_service(session_factory, github, oauth, clock)


async def _revoke(factory: SessionFactory, clock: MovingClock, github_id: int) -> Any:
    return await installer(factory, clock).on_authorization(
        envelope("github_app_authorization", "revoked", clock.now),
        {"action": "revoked", "sender": {"id": github_id}},
    )


async def _remove(
    factory: SessionFactory, clock: MovingClock, minute: float, *repositories: int
) -> Any:
    return await installer(factory, clock).on_installation_repositories(
        envelope("installation_repositories", "removed", at(minute)),
        repositories_payload("removed", at(minute), *repositories),
    )


# --- What a sync stores -----------------------------------------------------------


async def test_first_sync_stores_what_github_says_with_the_highest_role(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A, REPO_B, REPO_C, REPO_D, REPO_E)
    github.grant(
        INSTALLATION_ID,
        r701="admin",
        r702="maintain",
        r703="write",
        r704="triage",
        r705="read",
    )
    clock.advance(seconds=10)
    started = clock.now

    outcome = await service.sync_user(user_id)

    assert outcome is AccessSyncOutcome.SYNCED
    assert await access_rows(session_factory) == {
        (user_id, REPO_A): "admin",
        (user_id, REPO_B): "maintain",
        (user_id, REPO_C): "write",
        (user_id, REPO_D): "triage",
        (user_id, REPO_E): "read",
    }
    user = await user_row(session_factory, user_id)
    assert user.access_synced_at == started
    assert user.access_sync_retry_at is None
    assert await visible(session_factory, user_id, clock.now) == {
        REPO_A: "admin",
        REPO_B: "maintain",
        REPO_C: "write",
        REPO_D: "triage",
        REPO_E: "read",
    }
    # Asked with this user's own token.
    assert github.tokens_seen == [f"dummy-test-only-access-of-{GITHUB_USER_ID}"]


async def test_next_sync_replaces_the_whole_set(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A, REPO_B, REPO_C)
    github.grant(INSTALLATION_ID, r701="admin", r702="write")
    await service.sync_user(user_id)

    # At GitHub: lowered on A, removed from B, added to C.
    github.installations[INSTALLATION_ID] = {REPO_A: "read", REPO_C: "write"}
    clock.advance(minutes=15)
    await service.sync_user(user_id)

    assert await access_rows(session_factory) == {
        (user_id, REPO_A): "read",
        (user_id, REPO_C): "write",
    }
    assert (await user_row(session_factory, user_id)).access_synced_at == clock.now


async def test_user_who_lost_everything_at_github_keeps_nothing(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")
    await service.sync_user(user_id)

    github.installations.clear()
    clock.advance(minutes=15)
    outcome = await service.sync_user(user_id)

    # A complete answer that happens to be empty is still a complete answer.
    assert outcome is AccessSyncOutcome.SYNCED
    assert await access_rows(session_factory) == {}
    assert (await user_row(session_factory, user_id)).access_synced_at == clock.now


async def test_stored_time_is_when_github_was_asked_not_when_it_was_stored(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="read")
    started = clock.now

    async def github_is_slow() -> None:
        clock.advance(seconds=40)

    github.midway = github_is_slow
    await service.sync_user(user_id)

    # The answer is as old as the question, so the age counts from there.
    assert (await user_row(session_factory, user_id)).access_synced_at == started


async def test_only_known_active_and_matching_repositories_are_stored(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A, REPO_B)
    await install(session_factory, clock, REPO_C, installation_id=OTHER_INSTALLATION_ID)
    await _remove(session_factory, clock, 5, REPO_B)
    github.grant(
        INSTALLATION_ID,
        r701="admin",
        r702="admin",  # removed here: the App lost it
        r999="admin",  # never heard of
        r703="admin",  # belongs to the other installation
        r704=None,  # no ``permissions`` in GitHub's answer
    )
    # An installation GitHub lists but CodeSage does not know.
    github.grant(THIRD_INSTALLATION_ID, r701="admin")

    outcome = await service.sync_user(user_id)

    assert outcome is AccessSyncOutcome.SYNCED
    assert await access_rows(session_factory) == {(user_id, REPO_A): "admin"}
    # The unknown installation was not even asked about (1 + 1 requests,
    # the other known installation is not in GitHub's list for this user).
    assert github.requests == 2


async def test_suspended_installation_grants_nothing(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    await install(session_factory, clock, REPO_B, installation_id=OTHER_INSTALLATION_ID)
    # Suspended as CodeSage knows it (the webhook arrived) ...
    await installer(session_factory, clock).on_installation(
        envelope("installation", "suspend", at(3)),
        installation_payload("suspend", at(3), suspended_at=at(3)),
    )
    # ... and suspended only according to GitHub's answer.
    github.grant(INSTALLATION_ID, r701="admin")
    github.grant(OTHER_INSTALLATION_ID, r702="admin")
    github.suspended.add(OTHER_INSTALLATION_ID)

    await service.sync_user(user_id)

    assert await access_rows(session_factory) == {}
    assert github.requests == 1  # neither installation's repositories asked


async def test_installation_github_refuses_grants_nothing_but_others_count(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    await install(session_factory, clock, REPO_B, installation_id=OTHER_INSTALLATION_ID)
    github.grant(INSTALLATION_ID, r701="admin")
    github.grant(OTHER_INSTALLATION_ID, r702="write")
    await service.sync_user(user_id)
    assert len(await access_rows(session_factory)) == 2

    github.fail_installation[INSTALLATION_ID] = UserRequestRefusedError(404)
    clock.advance(minutes=15)
    outcome = await service.sync_user(user_id)

    assert outcome is AccessSyncOutcome.SYNCED
    assert await access_rows(session_factory) == {(user_id, REPO_B): "write"}


async def test_sync_refreshes_a_token_that_is_about_to_expire_first(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="read")
    clock.advance(hours=8)

    outcome = await service.sync_user(user_id)

    assert outcome is AccessSyncOutcome.SYNCED
    assert len(oauth.calls) == 1
    assert github.tokens_seen == ["dummy-test-only-new-access-0001"]
    assert await access_rows(session_factory) == {(user_id, REPO_A): "read"}


# --- User isolation --------------------------------------------------------------


async def test_each_user_gets_exactly_their_own_access(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    alice = await sign_in(session_factory, clock)
    bob = await sign_in(session_factory, clock, OTHER_USER)
    await install(session_factory, clock, REPO_A, REPO_B)
    await install(session_factory, clock, REPO_C, installation_id=OTHER_INSTALLATION_ID)

    github.grant(INSTALLATION_ID, r701="admin", r702="read")
    await service.sync_user(alice)
    github.installations = {OTHER_INSTALLATION_ID: {REPO_C: "write"}}
    await service.sync_user(bob)

    assert await visible(session_factory, alice, clock.now) == {
        REPO_A: "admin",
        REPO_B: "read",
    }
    assert await visible(session_factory, bob, clock.now) == {REPO_C: "write"}
    # Each sync asked with its own user's token.
    assert github.tokens_seen == [
        f"dummy-test-only-access-of-{GITHUB_USER_ID}",
        f"dummy-test-only-access-of-{OTHER_USER}",
    ]


async def test_one_users_sync_never_changes_another_users_rows(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    alice = await sign_in(session_factory, clock)
    bob = await sign_in(session_factory, clock, OTHER_USER)
    await install(session_factory, clock, REPO_A, REPO_B)
    github.grant(INSTALLATION_ID, r701="admin", r702="admin")
    await service.sync_user(bob)
    bob_synced = (await user_row(session_factory, bob)).access_synced_at

    # Alice: first the same repositories with other roles, then nothing,
    # then a failure, then a rejected token.
    clock.advance(minutes=1)
    github.installations[INSTALLATION_ID] = {REPO_A: "read", REPO_B: "triage"}
    await service.sync_user(alice)
    github.installations.clear()
    clock.advance(minutes=1)
    await service.sync_user(alice)
    github.fail = GitHubUnavailableError("HTTP 500")
    clock.advance(minutes=3)
    await service.sync_user(alice)
    github.fail = UserTokenRejectedError()
    clock.advance(minutes=3)
    assert await service.sync_user(alice) is AccessSyncOutcome.ACCESS_ENDED

    assert await access_rows(session_factory) == {
        (bob, REPO_A): "admin",
        (bob, REPO_B): "admin",
    }
    bob_row = await user_row(session_factory, bob)
    assert bob_row.access_synced_at == bob_synced
    assert bob_row.access_sync_retry_at is None
    assert [c.user_id for c in await all_credentials(session_factory)] == [bob]
    assert [s.user_id for s in await active_sessions(session_factory)] == [bob]
    assert await visible(session_factory, alice, clock.now) == {}


async def test_effective_access_is_asked_per_user_and_never_mixes(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    alice = await sign_in(session_factory, clock)
    bob = await sign_in(session_factory, clock, OTHER_USER)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")
    await service.sync_user(alice)

    # Bob signed in and has never been synced: nothing, whatever exists.
    assert await service.effective_access(bob) == []
    assert [a.github_repository_id for a in await service.effective_access(alice)] == [
        REPO_A
    ]
    # A user id that does not exist sees nothing either.
    assert await service.effective_access(987654) == []


# --- Fail closed -------------------------------------------------------------------


async def test_access_counts_for_45_minutes_and_not_one_second_longer(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")
    await service.sync_user(user_id)
    synced = clock.now

    just_inside = synced + MAX_AGE - timedelta(seconds=1)
    assert await visible(session_factory, user_id, just_inside) == {REPO_A: "admin"}
    assert await visible(session_factory, user_id, synced + MAX_AGE) == {}
    # The row is still in the table. It simply no longer counts.
    assert len(await access_rows(session_factory)) == 1


async def test_failing_syncs_do_not_extend_access(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")
    await service.sync_user(user_id)
    synced = clock.now

    # GitHub is down from now on. Every attempt fails.
    github.fail = GitHubUnavailableError("network error")
    for _ in range(5):
        clock.advance(minutes=11)
        assert await service.sync_user(user_id) is AccessSyncOutcome.UNAVAILABLE
        assert (await user_row(session_factory, user_id)).access_synced_at == synced

    # 44 minutes after the last good sync: still counted. 45: gone.
    assert await visible(session_factory, user_id, synced + timedelta(minutes=44))
    assert await visible(session_factory, user_id, clock.now) == {}
    # GitHub is back: one good sync restores it.
    github.fail = None
    clock.advance(minutes=3)
    assert await service.sync_user(user_id) is AccessSyncOutcome.SYNCED
    assert await visible(session_factory, user_id, clock.now) == {REPO_A: "admin"}


async def test_dispatch_deletes_rows_that_are_too_old_and_only_those(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    old = await sign_in(session_factory, clock)
    fresh = await sign_in(session_factory, clock, OTHER_USER)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")
    await service.sync_user(old)
    clock.advance(minutes=30)
    await service.sync_user(fresh)
    clock.advance(minutes=16)  # old: 46 minutes, fresh: 16 minutes

    queued: list[int] = []

    async def enqueue(user_id: int) -> bool:
        queued.append(user_id)
        return True

    report = await service.dispatch(enqueue)

    assert report.expired_rows == 1
    assert await access_rows(session_factory) == {(fresh, REPO_A): "admin"}
    # And both are due again: one is too old, one reached the interval.
    assert sorted(queued) == sorted([old, fresh])


async def test_row_that_was_not_written_by_the_last_complete_sync_counts_for_nothing(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    # Defence in depth: a row with a different time stamp than the user's
    # last sync is a leftover, however it got there.
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")
    await service.sync_user(user_id)
    assert await visible(session_factory, user_id, clock.now) == {REPO_A: "admin"}

    async with session_factory() as session, session.begin():
        await user_queries.record_access_sync(
            session, TEST, user_id, clock.now + timedelta(seconds=5)
        )

    assert await visible(session_factory, user_id, clock.now) == {}


# --- Failures keep what was there ---------------------------------------------------


@pytest.mark.parametrize(
    ("asked", "waits"),
    [
        (None, timedelta(minutes=5)),
        (0, timedelta(minutes=1)),
        (5, timedelta(minutes=1)),
        (600, timedelta(minutes=10)),
        (86400, timedelta(hours=1)),
    ],
)
async def test_rate_limit_waits_as_long_as_github_asks_within_bounds(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
    asked: int | None,
    waits: timedelta,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")
    await service.sync_user(user_id)
    clock.advance(minutes=16)
    github.fail = GitHubUnavailableError("rate limited", retry_after_seconds=asked)

    outcome = await service.sync_user(user_id)

    assert outcome is AccessSyncOutcome.RATE_LIMITED
    user = await user_row(session_factory, user_id)
    assert user.access_sync_retry_at == clock.now + waits
    # The rows are untouched (and keep ageing).
    assert await access_rows(session_factory) == {(user_id, REPO_A): "admin"}

    # The dispatcher leaves the user alone until the time has passed.
    queued: list[int] = []

    async def enqueue(queued_id: int) -> bool:
        queued.append(queued_id)
        return True

    clock.now += waits - timedelta(seconds=1)
    await service.dispatch(enqueue)
    assert queued == []
    clock.advance(seconds=1)
    await service.dispatch(enqueue)
    assert queued == [user_id]


async def test_rate_limit_half_way_through_stores_nothing_of_that_sync(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    await install(session_factory, clock, REPO_B, installation_id=OTHER_INSTALLATION_ID)
    github.grant(INSTALLATION_ID, r701="admin")
    github.grant(OTHER_INSTALLATION_ID, r702="admin")
    await service.sync_user(user_id)
    synced = clock.now

    # Next time the first installation is listed, the second one is not.
    github.installations[INSTALLATION_ID] = {}
    github.fail_installation[OTHER_INSTALLATION_ID] = GitHubUnavailableError(
        "rate limited", retry_after_seconds=120
    )
    clock.advance(minutes=15)
    outcome = await service.sync_user(user_id)

    # Half an answer replaces nothing: not even the part that did arrive.
    assert outcome is AccessSyncOutcome.RATE_LIMITED
    assert await access_rows(session_factory) == {
        (user_id, REPO_A): "admin",
        (user_id, REPO_B): "admin",
    }
    assert (await user_row(session_factory, user_id)).access_synced_at == synced


async def test_successful_sync_clears_the_waiting_time(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    github.fail = GitHubUnavailableError("timeout")
    await service.sync_user(user_id)
    assert (
        await user_row(session_factory, user_id)
    ).access_sync_retry_at == clock.now + RETRY_AFTER_FAILURE

    github.fail = None
    clock.advance(minutes=2)
    await service.sync_user(user_id)

    assert (await user_row(session_factory, user_id)).access_sync_retry_at is None


async def test_listing_beyond_the_request_budget_stores_nothing(
    session_factory: SessionFactory,
    github: StubGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    service = sync_service(session_factory, github, oauth, clock, max_requests=2)
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    await install(session_factory, clock, REPO_B, installation_id=OTHER_INSTALLATION_ID)
    github.grant(INSTALLATION_ID, r701="admin")
    github.grant(OTHER_INSTALLATION_ID, r702="admin")

    outcome = await service.sync_user(user_id)

    # 1 request for the installations + 2 for repositories = 3 > 2.
    assert outcome is AccessSyncOutcome.TOO_LARGE
    assert await access_rows(session_factory) == {}
    user = await user_row(session_factory, user_id)
    assert user.access_synced_at is None
    assert user.access_sync_retry_at == clock.now + RETRY_AFTER_DEAD_END


async def test_listing_beyond_the_time_budget_stores_nothing(
    session_factory: SessionFactory,
    github: StubGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    service = sync_service(session_factory, github, oauth, clock, max_seconds=0.0)
    user_id = await sign_in(session_factory, clock)

    assert await service.sync_user(user_id) is AccessSyncOutcome.TOO_LARGE
    assert github.requests == 0


async def test_refusal_of_the_installations_listing_is_a_failure_not_an_empty_list(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")
    await service.sync_user(user_id)

    github.fail = UserRequestRefusedError(403)
    clock.advance(minutes=15)
    outcome = await service.sync_user(user_id)

    assert outcome is AccessSyncOutcome.UNAVAILABLE
    assert await access_rows(session_factory) == {(user_id, REPO_A): "admin"}


async def test_refresh_problems_are_failures_that_keep_everything(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    clock.advance(hours=8)

    oauth.fail = GitHubUnavailableError("timeout")
    assert await service.sync_user(user_id) is AccessSyncOutcome.UNAVAILABLE
    oauth.fail = GitHubUnavailableError("rate limited", retry_after_seconds=90)
    assert await service.sync_user(user_id) is AccessSyncOutcome.RATE_LIMITED
    oauth.fail = TokenRefreshRefusedError(
        "incorrect_client_credentials", token_is_dead=False
    )
    assert await service.sync_user(user_id) is AccessSyncOutcome.UNAVAILABLE

    assert len(await all_credentials(session_factory)) == 1
    assert len(await active_sessions(session_factory)) == 1
    assert github.requests == 0


async def test_user_without_tokens_is_skipped(
    session_factory: SessionFactory,
    github: StubGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    service = sync_service(session_factory, github, oauth, clock)
    user_id = await sign_in(session_factory, clock)

    assert await service.sync_user(987654) is AccessSyncOutcome.NO_TOKEN

    # Stored, but written with a key that is not configured here.
    from app.services.credentials import TokenVault
    from app.services.user_tokens import UserTokenService

    service.tokens = UserTokenService(
        session_factory,
        TokenVault(cipher(DUMMY_OTHER_KEY)),
        oauth,  # type: ignore[arg-type]
        clock,
    )
    assert await service.sync_user(user_id) is AccessSyncOutcome.NO_TOKEN
    user = await user_row(session_factory, user_id)
    # The short wait: a new sign-in stores readable tokens and its first
    # sync must not be held back for half an hour.
    assert user.access_sync_retry_at == clock.now + RETRY_AFTER_FAILURE
    assert github.requests == 0
    assert len(await all_credentials(session_factory)) == 1


# --- A rejected token ends access -----------------------------------------------------


async def test_token_rejected_by_github_ends_access(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")
    await service.sync_user(user_id)

    # The user revoked the App at GitHub; the webhook never arrived.
    github.fail = UserTokenRejectedError()
    clock.advance(minutes=15)
    outcome = await service.sync_user(user_id)

    assert outcome is AccessSyncOutcome.ACCESS_ENDED
    assert await access_rows(session_factory) == {}
    assert await all_credentials(session_factory) == []
    assert await active_sessions(session_factory) == []
    user = await user_row(session_factory, user_id)
    assert (user.access_synced_at, user.access_sync_requested_at) == (None, None)


async def test_dead_refresh_token_found_by_a_sync_ends_access(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")
    await service.sync_user(user_id)
    clock.advance(hours=8)
    oauth.fail = TokenRefreshRefusedError("bad_refresh_token", token_is_dead=True)

    assert await service.sync_user(user_id) is AccessSyncOutcome.ACCESS_ENDED

    assert await access_rows(session_factory) == {}
    assert await all_credentials(session_factory) == []
    assert await active_sessions(session_factory) == []


async def test_rejection_of_a_token_that_was_replaced_meanwhile_ends_nothing(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")

    async def user_signs_in_again() -> None:
        await sign_in(session_factory, clock, access="dummy-test-only-newer-access")

    # The sync holds the OLD token. While it runs the user signs in again;
    # then GitHub rejects the old token.
    github.midway = user_signs_in_again
    github.fail_installation[INSTALLATION_ID] = UserTokenRejectedError()
    outcome = await service.sync_user(user_id)

    assert outcome is AccessSyncOutcome.STALE
    # The new tokens and both logins are still there.
    assert len(await all_credentials(session_factory)) == 1
    assert len(await active_sessions(session_factory)) == 2


# --- A sync that was overtaken stores nothing -----------------------------------------


async def test_revocation_during_a_sync_is_not_undone_by_it(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")
    await service.sync_user(user_id)
    clock.advance(minutes=15)

    async def user_revokes_the_app() -> None:
        await _revoke(session_factory, clock, GITHUB_USER_ID)

    # GitHub answered the listing BEFORE the revocation, so the answer
    # still names the repository. It must not be written back.
    github.midway = user_revokes_the_app
    outcome = await service.sync_user(user_id)

    assert outcome is AccessSyncOutcome.STALE
    assert await access_rows(session_factory) == {}
    assert await all_credentials(session_factory) == []
    assert (await user_row(session_factory, user_id)).access_synced_at is None


async def test_revocation_then_new_sign_in_during_a_sync_still_discards_it(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")

    async def revoke_and_come_back() -> None:
        await _revoke(session_factory, clock, GITHUB_USER_ID)
        clock.advance(seconds=5)
        await sign_in(session_factory, clock, access="dummy-test-only-newer-access")

    github.midway = revoke_and_come_back
    outcome = await service.sync_user(user_id)

    # There ARE tokens again, but not the ones this sync asked with.
    assert outcome is AccessSyncOutcome.STALE
    assert await access_rows(session_factory) == {}
    # The new sign-in asked for a sync of its own, so nothing is lost.
    user = await user_row(session_factory, user_id)
    assert user.access_synced_at is None
    assert user.access_sync_requested_at == clock.now


async def test_older_sync_finishing_late_does_not_overwrite_a_newer_one(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A, REPO_B)
    # What the OLD sync is told: A only.
    github.grant(INSTALLATION_ID, r701="read")
    newer = sync_service(session_factory, StubGitHub(), oauth, clock)
    newer.github.grant(INSTALLATION_ID, r701="admin", r702="admin")  # type: ignore[attr-defined]

    async def a_newer_sync_runs_to_the_end() -> None:
        clock.advance(seconds=2)
        assert await newer.sync_user(user_id) is AccessSyncOutcome.SYNCED

    github.midway = a_newer_sync_runs_to_the_end
    newer_started = clock.now + timedelta(seconds=2)
    outcome = await service.sync_user(user_id)

    assert outcome is AccessSyncOutcome.STALE
    assert await access_rows(session_factory) == {
        (user_id, REPO_A): "admin",
        (user_id, REPO_B): "admin",
    }
    user = await user_row(session_factory, user_id)
    assert user.access_synced_at == newer_started


async def test_repository_removed_during_a_sync_is_not_granted(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A, REPO_B)
    github.grant(INSTALLATION_ID, r701="admin", r702="admin")

    async def owner_removes_a_repository() -> None:
        await _remove(session_factory, clock, 5, REPO_B)

    github.midway = owner_removes_a_repository
    outcome = await service.sync_user(user_id)

    # GitHub's (older) answer still listed B. What is stored is checked
    # against the repositories as they are at the moment of storing.
    assert outcome is AccessSyncOutcome.SYNCED
    assert await access_rows(session_factory) == {(user_id, REPO_A): "admin"}


async def test_uninstall_during_a_sync_grants_nothing(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")

    async def owner_uninstalls() -> None:
        await installer(session_factory, clock).on_installation(
            envelope("installation", "deleted", at(5)),
            installation_payload("deleted", at(5)),
        )

    github.midway = owner_uninstalls
    await service.sync_user(user_id)

    assert await access_rows(session_factory) == {}


async def test_repository_listed_without_any_permission_grants_nothing(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A, REPO_B)
    # GitHub lists B, but says nothing about what the user may do there.
    github.grant(INSTALLATION_ID, r701="read", r702=None)

    outcome = await service.sync_user(user_id)

    # "Listed" is not "permitted". The rest of the answer still counts.
    assert outcome is AccessSyncOutcome.SYNCED
    assert await access_rows(session_factory) == {(user_id, REPO_A): "read"}


async def test_suspension_during_a_sync_stores_no_row_at_all(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")

    async def owner_suspends() -> None:
        await installer(session_factory, clock).on_installation(
            envelope("installation", "suspend", at(5)),
            installation_payload("suspend", at(5), suspended_at=at(5)),
        )

    github.midway = owner_suspends
    outcome = await service.sync_user(user_id)

    # Not "stored but hidden": the row is never written.
    assert outcome is AccessSyncOutcome.SYNCED
    assert await access_rows(session_factory) == {}


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE repositories SET removed_at = now()",
        "UPDATE installations SET suspended_at = now()",
        "UPDATE installations SET uninstalled_at = now()",
    ],
    ids=["repository-removed", "installation-suspended", "installation-uninstalled"],
)
async def test_each_condition_holds_by_itself_even_if_a_row_was_left_behind(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
    statement: str,
) -> None:
    # The webhook handlers delete access rows together with the change.
    # This puts the database into a state they never leave behind (the
    # change WITHOUT the deletion), to show that reading and writing do
    # not depend on the handlers having done their part.
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")
    await service.sync_user(user_id)
    assert await visible(session_factory, user_id, clock.now) == {REPO_A: "admin"}

    async with session_factory() as session, session.begin():
        await session.execute(text(statement))

    # Reading: the leftover row counts for nothing.
    assert len(await access_rows(session_factory)) == 1
    assert await visible(session_factory, user_id, clock.now) == {}
    # Writing: a sync that still has GitHub's older answer in its hands
    # (the installation was listed before the change) stores no row.
    clock.advance(seconds=1)
    async with session_factory() as session, session.begin():
        result = await access_queries.replace_user_access(
            session,
            TEST,
            user_id,
            [access_queries.AccessGrant(INSTALLATION_ID, REPO_A, "admin")],
            clock.now,
        )
    assert (result.granted, result.skipped) == (0, 1)
    assert await access_rows(session_factory) == {}


async def test_row_exactly_as_old_as_the_limit_is_deleted_and_counts_for_nothing(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")
    await service.sync_user(user_id)

    async def nobody(_: int) -> bool:
        return False

    # One second short of the limit: counts, and stays.
    clock.now += MAX_AGE - timedelta(seconds=1)
    assert await visible(session_factory, user_id, clock.now) == {REPO_A: "admin"}
    assert (await service.dispatch(nobody)).expired_rows == 0
    # Exactly at the limit: both rules agree that it is over.
    clock.advance(seconds=1)
    assert await visible(session_factory, user_id, clock.now) == {}
    assert (await service.dispatch(nobody)).expired_rows == 1
    assert await access_rows(session_factory) == {}


async def test_repository_that_moved_to_another_installation_stops_counting(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A, REPO_B)
    github.grant(INSTALLATION_ID, r701="admin", r702="admin")
    await service.sync_user(user_id)

    # A was transferred to another owner, who has the App installed too.
    # Only the "added" side of the move has arrived.
    await install(
        session_factory,
        clock,
        REPO_A,
        installation_id=OTHER_INSTALLATION_ID,
        minute=5,
    )

    # The row is still there, listed under the old installation ...
    assert (user_id, REPO_A) in await access_rows(session_factory)
    # ... and counts for nothing, at once, without waiting for a sync.
    assert await visible(session_factory, user_id, clock.now) == {REPO_B: "admin"}


# --- Really at the same time ----------------------------------------------------------


async def test_removal_waits_for_a_sync_that_is_storing_and_then_wins(
    committing_sessions: SessionFactory,
    github: StubGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(committing_sessions, clock)
    await install(committing_sessions, clock, REPO_A, REPO_B)
    grants = [
        access_queries.AccessGrant(INSTALLATION_ID, REPO_A, "admin"),
        access_queries.AccessGrant(INSTALLATION_ID, REPO_B, "admin"),
    ]

    # The storing step of a sync, held open before its commit.
    async with committing_sessions() as session, session.begin():
        await user_queries.lock_user(session, TEST, user_id)
        await access_queries.replace_user_access(
            session, TEST, user_id, grants, clock.now
        )
        removal = asyncio.create_task(_remove(committing_sessions, clock, 5, REPO_B))
        await asyncio.sleep(0.3)
        # The webhook cannot pass the installation the sync has locked.
        assert not removal.done()
    await removal

    # It ran after the sync and deleted the row the sync had just written.
    assert await access_rows(committing_sessions) == {(user_id, REPO_A): "admin"}


async def test_sync_waits_for_a_removal_in_progress_and_then_sees_it(
    committing_sessions: SessionFactory,
    github: StubGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    service = sync_service(committing_sessions, github, oauth, clock)
    user_id = await sign_in(committing_sessions, clock)
    await install(committing_sessions, clock, REPO_A, REPO_B)
    github.grant(INSTALLATION_ID, r701="admin", r702="admin")
    handler = installer(committing_sessions, clock).service

    # The removal's transaction, held open before its commit.
    async with committing_sessions() as session, session.begin():
        await handler.on_installation_repositories(
            session,
            envelope("installation_repositories", "removed", at(5)),
            repositories_payload("removed", at(5), REPO_B),
        )
        sync = asyncio.create_task(service.sync_user(user_id))
        await asyncio.sleep(0.3)
        assert not sync.done()
    assert await sync is AccessSyncOutcome.SYNCED

    assert await access_rows(committing_sessions) == {(user_id, REPO_A): "admin"}


async def test_two_syncs_of_one_user_at_once_leave_one_consistent_result(
    committing_sessions: SessionFactory,
    github: StubGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    service = sync_service(committing_sessions, github, oauth, clock)
    user_id = await sign_in(committing_sessions, clock)
    await install(committing_sessions, clock, REPO_A, REPO_B)
    github.grant(INSTALLATION_ID, r701="admin", r702="write")

    results = await both(*(service.sync_user(user_id) for _ in range(6)))

    assert all(isinstance(r, AccessSyncOutcome) for r in results), results
    # Same start time for all: one is stored, the others find it and stop.
    assert results.count(AccessSyncOutcome.SYNCED) == 1
    assert results.count(AccessSyncOutcome.STALE) == 5
    assert await access_rows(committing_sessions) == {
        (user_id, REPO_A): "admin",
        (user_id, REPO_B): "write",
    }


async def test_syncs_of_different_users_run_side_by_side(
    committing_sessions: SessionFactory,
    github: StubGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    service = sync_service(committing_sessions, github, oauth, clock)
    users = [
        await sign_in(committing_sessions, clock, 50_000 + n, login=f"user-{n}")
        for n in range(6)
    ]
    await install(committing_sessions, clock, REPO_A, REPO_B)
    github.grant(INSTALLATION_ID, r701="admin", r702="read")

    results = await both(*(service.sync_user(user_id) for user_id in users))

    # They share the installation (locked FOR SHARE by each): no waiting
    # on each other, no deadlock, everybody stored.
    assert results == [AccessSyncOutcome.SYNCED] * 6
    assert len(await access_rows(committing_sessions)) == 12


async def test_sync_and_revocation_at_once_end_with_no_access(
    committing_sessions: SessionFactory,
    github: StubGitHub,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    service = sync_service(committing_sessions, github, oauth, clock)
    user_id = await sign_in(committing_sessions, clock)
    await install(committing_sessions, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")

    for _ in range(5):
        results = await both(
            service.sync_user(user_id),
            _revoke(committing_sessions, clock, GITHUB_USER_ID),
        )
        assert all(not isinstance(r, Exception) for r in results), results
        # Whichever ran first: after a revocation nothing is left.
        assert await access_rows(committing_sessions) == {}
        assert await all_credentials(committing_sessions) == []
        clock.advance(seconds=1)
        await sign_in(committing_sessions, clock)


# --- Who is due, and when -------------------------------------------------------------


async def _due(service: AccessSyncService) -> list[int]:
    queued: list[int] = []

    async def enqueue(user_id: int) -> bool:
        queued.append(user_id)
        return True

    await service.dispatch(enqueue)
    return queued


async def test_new_sign_in_is_due_at_once_and_not_again_after_its_sync(
    session_factory: SessionFactory,
    service: AccessSyncService,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)

    assert await _due(service) == [user_id]
    await service.sync_user(user_id)
    assert await _due(service) == []


async def test_user_is_due_again_when_the_interval_has_passed(
    session_factory: SessionFactory,
    service: AccessSyncService,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await service.sync_user(user_id)

    clock.now += INTERVAL
    assert await _due(service) == []  # exactly the interval: not yet
    clock.advance(seconds=1)
    assert await _due(service) == [user_id]


async def test_sign_in_asks_for_a_sync_even_right_after_one(
    session_factory: SessionFactory,
    service: AccessSyncService,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await service.sync_user(user_id)
    clock.advance(seconds=30)

    await sign_in(session_factory, clock)

    assert await _due(service) == [user_id]


async def test_sync_that_started_before_the_request_does_not_satisfy_it(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    clock.advance(seconds=1)

    async def owner_adds_a_repository() -> None:
        # The event names this user as its sender. GitHub was asked before
        # it happened, so this sync's answer does not contain REPO_B.
        clock.advance(seconds=1)
        await installer(session_factory, clock).on_installation_repositories(
            envelope("installation_repositories", "added", at(5)),
            {
                **repositories_payload("added", at(5), REPO_B),
                "sender": {"id": GITHUB_USER_ID, "login": LOGIN_NAME},
            },
        )

    github.grant(INSTALLATION_ID, r701="admin")
    github.midway = owner_adds_a_repository
    assert await service.sync_user(user_id) is AccessSyncOutcome.SYNCED

    # Stored, but the request is newer than the START of that sync.
    assert await _due(service) == [user_id]


async def test_users_nobody_is_looking_at_are_not_synced(
    session_factory: SessionFactory,
    service: AccessSyncService,
    clock: MovingClock,
) -> None:
    signed_out = await sign_in(session_factory, clock)
    idle = await sign_in(session_factory, clock, OTHER_USER)
    revoked = await sign_in(session_factory, clock, 50_001, login="third")
    async with session_factory() as session, session.begin():
        from sqlalchemy import text

        await session.execute(
            text("UPDATE sessions SET revoked_at = :now WHERE user_id = :id"),
            {"now": clock.now, "id": signed_out},
        )
        # Tokens deleted (as after a revocation); the login row stays.
        await session.execute(
            text("DELETE FROM user_credentials WHERE user_id = :id"), {"id": revoked}
        )

    assert await _due(service) == [idle]
    # Idle for longer than the idle limit: the session no longer counts.
    clock.now += IDLE
    assert await _due(service) == []


async def test_most_overdue_users_go_first_and_a_run_is_limited(
    session_factory: SessionFactory,
    service: AccessSyncService,
    clock: MovingClock,
) -> None:
    first = await sign_in(session_factory, clock, 50_001, login="a")
    second = await sign_in(session_factory, clock, 50_002, login="b")
    never = await sign_in(session_factory, clock, 50_003, login="c")
    await service.sync_user(first)
    clock.advance(minutes=1)
    await service.sync_user(second)
    clock.advance(minutes=20)

    assert await _due(service) == [never, first, second]

    async with session_factory() as session:
        limited = await user_queries.list_due_for_access_sync(
            session,
            TEST,
            now=clock.now,
            synced_before=clock.now - INTERVAL,
            idle_since=clock.now - IDLE,
            limit=2,
        )
    assert limited == [never, first]
    assert DISPATCH_LIMIT == 100


async def test_dispatch_counts_what_was_really_queued(
    session_factory: SessionFactory,
    service: AccessSyncService,
    clock: MovingClock,
) -> None:
    one = await sign_in(session_factory, clock)
    await sign_in(session_factory, clock, OTHER_USER)

    async def enqueue(user_id: int) -> bool:
        # False: a job for this user is already waiting or running.
        return user_id == one

    report = await service.dispatch(enqueue)

    assert (report.due, report.queued, report.expired_rows) == (2, 1, 0)


# --- A queued job looks again before it asks GitHub -----------------------------------


async def test_job_syncs_a_user_who_is_due(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    github.grant(INSTALLATION_ID, r701="admin")

    assert await service.sync_if_due(user_id) is AccessSyncOutcome.SYNCED
    assert await access_rows(session_factory) == {(user_id, REPO_A): "admin"}


async def test_second_job_right_after_a_sync_does_not_ask_github_again(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await service.sync_if_due(user_id)
    asked = github.requests

    # Queued twice for one reason (sign-in and dispatcher, for example).
    clock.advance(seconds=1)
    assert await service.sync_if_due(user_id) is AccessSyncOutcome.NOT_DUE

    assert github.requests == asked


@pytest.mark.parametrize(
    ("retry_after", "waited"),
    [(600, timedelta(minutes=10)), (None, RATE_LIMIT_DEFAULT_WAIT)],
)
async def test_no_job_asks_github_during_the_wait_after_a_rate_limit(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
    retry_after: int | None,
    waited: timedelta,
) -> None:
    user_id = await sign_in(session_factory, clock)
    github.fail = GitHubUnavailableError(
        "rate limited", retry_after_seconds=retry_after
    )
    assert await service.sync_if_due(user_id) is AccessSyncOutcome.RATE_LIMITED
    github.fail = None
    asked = github.requests

    # However the next jobs got queued: the dispatcher racing the first
    # job, or the user signing in again in the meantime.
    clock.advance(seconds=5)
    assert await service.sync_if_due(user_id) is AccessSyncOutcome.NOT_DUE
    await sign_in(session_factory, clock)
    assert await service.sync_if_due(user_id) is AccessSyncOutcome.NOT_DUE
    clock.now += waited - timedelta(seconds=6)
    assert await service.sync_if_due(user_id) is AccessSyncOutcome.NOT_DUE
    assert github.requests == asked

    # When the time GitHub asked for is over, the next job goes ahead.
    clock.advance(seconds=1)
    assert await service.sync_if_due(user_id) is AccessSyncOutcome.SYNCED
    assert github.requests > asked


async def test_job_for_a_user_who_signed_out_or_lost_their_tokens_does_nothing(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    signed_out = await sign_in(session_factory, clock)
    no_tokens = await sign_in(session_factory, clock, OTHER_USER)
    async with session_factory() as session, session.begin():
        await sessions_repo.revoke_user_sessions(session, TEST, signed_out, clock.now)
        await user_credentials.delete_credential(session, TEST, no_tokens)

    outcomes = [
        await service.sync_if_due(signed_out),
        await service.sync_if_due(no_tokens),
        await service.sync_if_due(999_999),
    ]

    assert outcomes == [AccessSyncOutcome.NOT_DUE] * 3
    assert github.requests == 0


async def test_on_demand_sync_does_not_ask_whether_the_user_is_due(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    # What `access-check --sync` calls: the developer said "now".
    user_id = await sign_in(session_factory, clock)
    await service.sync_user(user_id)
    asked = github.requests
    clock.advance(seconds=1)

    assert await service.sync_user(user_id) is AccessSyncOutcome.SYNCED
    assert github.requests > asked


async def test_job_and_dispatcher_agree_on_who_is_due(
    session_factory: SessionFactory,
    service: AccessSyncService,
    clock: MovingClock,
) -> None:
    # One rule, two readers. If they disagreed, the dispatcher would queue
    # jobs that do nothing, every minute, for ever.
    synced = await sign_in(session_factory, clock)
    waiting = await sign_in(session_factory, clock, OTHER_USER)
    fresh = await sign_in(session_factory, clock, 55555)
    await service.sync_user(synced)
    async with session_factory() as session, session.begin():
        await user_queries.defer_access_sync(
            session, TEST, waiting, clock.now + timedelta(minutes=2)
        )
    clock.advance(seconds=1)

    listed = await _due(service)

    assert listed == [fresh]
    for user_id in (synced, waiting, fresh):
        outcome = await service.sync_if_due(user_id)
        assert (outcome is not AccessSyncOutcome.NOT_DUE) == (user_id in listed)


# --- Logs -----------------------------------------------------------------------------


async def test_log_lines_hold_ids_counts_and_fixed_words_only(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A, REPO_B)
    github.grant(INSTALLATION_ID, r701="admin", r999="read")
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    await service.sync_user(user_id)
    github.fail = GitHubUnavailableError("rate limited", retry_after_seconds=77)
    await service.sync_user(user_id)
    github.fail = UserTokenRejectedError()
    await service.sync_user(user_id)

    lines = [json.loads(line) for line in buffer.getvalue().splitlines()]
    by_event = {line["event"]: line for line in lines}
    synced = by_event["access_synced"]
    assert {
        key: synced[key]
        for key in (
            "user_id",
            "installations_seen",
            "installations_known",
            "installations_refused",
            "repositories_listed",
            "granted",
            "removed",
            "skipped",
            "requests",
        )
    } == {
        "user_id": user_id,
        "installations_seen": 1,
        "installations_known": 1,
        "installations_refused": 0,
        "repositories_listed": 2,
        "granted": 1,
        "removed": 0,
        "skipped": 1,
        "requests": 2,
    }
    failed = by_event["access_sync_failed"]
    assert (failed["result"], failed["detail"], failed["retry_in_seconds"]) == (
        "rate_limited",
        "rate limited",
        77,
    )
    ended = by_event["github_access_ended"]
    assert (ended["reason"], ended["repositories_removed"], ended["logins_ended"]) == (
        "rejected_by_github",
        1,
        1,
    )
    logged = buffer.getvalue()
    for secret in (
        f"dummy-test-only-access-of-{GITHUB_USER_ID}",
        f"dummy-test-only-refresh-of-{GITHUB_USER_ID}",
        LOGIN_NAME,
        LOGIN_MARKER,
        REPO_NAME_MARKER,
    ):
        assert secret not in logged
    # No field was blanked by the log filter: none has a telling name.
    assert "[REDACTED]" not in logged
