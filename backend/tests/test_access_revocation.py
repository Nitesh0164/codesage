"""Taking access away, against real PostgreSQL.

- A user revokes the App at GitHub (``github_app_authorization``).
- An installation is uninstalled or suspended, or repositories are removed.

In every case the rows go in the SAME transaction as the event, for the
right users only, and nothing is ended that the event does not cover.
"""

import asyncio
import io
import json
from typing import Any

import pytest

from app.core.logging import configure_logging
from app.services.access_sync import AccessSyncOutcome, AccessSyncService
from app.services.installations import SyncResult
from app.services.revocation import end_github_access
from support.access import (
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
    MovingClock,
    SessionFactory,
    active_sessions,
    all_credentials,
    all_sessions,
    all_users,
)
from support.installations import (
    INSTALLATION_ID,
    LOGIN_MARKER,
    OTHER_INSTALLATION_ID,
    REPO_A,
    REPO_B,
    REPO_C,
    RecordingTokenCache,
    TransactionalSync,
    at,
    envelope,
    installation_payload,
    repositories_payload,
)
from support.oauth import GITHUB_USER_ID, LOGIN_NAME

OTHER_USER = 42424


@pytest.fixture
def clock() -> MovingClock:
    return MovingClock()


@pytest.fixture
def github() -> StubGitHub:
    return StubGitHub()


@pytest.fixture
def service(
    session_factory: SessionFactory, github: StubGitHub, clock: MovingClock
) -> AccessSyncService:
    return sync_service(session_factory, github, StubOAuth(), clock)


@pytest.fixture
def events(session_factory: SessionFactory, clock: MovingClock) -> TransactionalSync:
    return installer(session_factory, clock)


def _revoked(
    github_user_id: int, received: Any, delivery_id: str | None = None
) -> tuple[Any, dict[str, Any]]:
    return (
        envelope(
            "github_app_authorization", "revoked", received, delivery_id=delivery_id
        ),
        {"action": "revoked", "sender": {"id": github_user_id, "login": LOGIN_MARKER}},
    )


async def _two_users_with_access(
    factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> tuple[int, int]:
    """Alice and Bob, both synced: A and B through one installation, C
    through another."""
    alice = await sign_in(factory, clock)
    bob = await sign_in(factory, clock, OTHER_USER)
    await install(factory, clock, REPO_A, REPO_B)
    await install(factory, clock, REPO_C, installation_id=OTHER_INSTALLATION_ID)
    github.grant(INSTALLATION_ID, r701="admin", r702="write")
    github.grant(OTHER_INSTALLATION_ID, r703="read")
    await service.sync_user(alice)
    await service.sync_user(bob)
    assert len(await access_rows(factory)) == 6
    return alice, bob


# --- The user revoked the App ------------------------------------------------------


async def test_revocation_ends_everything_of_that_user_and_nothing_of_another(
    session_factory: SessionFactory,
    service: AccessSyncService,
    events: TransactionalSync,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    alice, bob = await _two_users_with_access(session_factory, service, github, clock)
    # Alice is signed in on a second device as well.
    clock.advance(minutes=1)
    await sign_in(session_factory, clock)
    clock.advance(minutes=1)

    result = await events.on_authorization(*_revoked(GITHUB_USER_ID, clock.now))

    assert result is SyncResult.APPLIED
    # Alice: no tokens, no rows, no login anywhere, nothing "fresh".
    assert [c.user_id for c in await all_credentials(session_factory)] == [bob]
    assert {user for user, _ in await access_rows(session_factory)} == {bob}
    assert [s.user_id for s in await active_sessions(session_factory)] == [bob]
    row = await user_row(session_factory, alice)
    assert (
        row.access_synced_at,
        row.access_sync_requested_at,
        row.access_sync_retry_at,
    ) == (None, None, None)
    assert await visible(session_factory, alice, clock.now) == {}
    # Her account itself stays, and so do the ended sessions (as history).
    assert len(await all_users(session_factory)) == 2
    assert len(await all_sessions(session_factory)) == 3
    ended = [s for s in await all_sessions(session_factory) if s.user_id == alice]
    assert {s.revoked_at for s in ended} == {clock.now}
    # Bob sees exactly what he saw before.
    assert await visible(session_factory, bob, clock.now) == {
        REPO_A: "admin",
        REPO_B: "write",
        REPO_C: "read",
    }


async def test_same_revocation_delivered_twice_changes_nothing_the_second_time(
    session_factory: SessionFactory,
    service: AccessSyncService,
    events: TransactionalSync,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    await _two_users_with_access(session_factory, service, github, clock)
    received = clock.now

    first = await events.on_authorization(*_revoked(GITHUB_USER_ID, received, "d-1"))
    clock.advance(minutes=5)
    second = await events.on_authorization(*_revoked(GITHUB_USER_ID, received, "d-1"))

    assert (first, second) == (SyncResult.APPLIED, SyncResult.STALE)
    assert len(await access_rows(session_factory)) == 3


async def test_late_revocation_does_not_end_an_authorization_given_after_it(
    session_factory: SessionFactory,
    service: AccessSyncService,
    events: TransactionalSync,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    alice, _ = await _two_users_with_access(session_factory, service, github, clock)
    # The event arrived (and was recorded) now, but its job only runs later.
    received = clock.now
    # Meanwhile the user authorized the App again and signed in.
    clock.advance(minutes=2)
    await sign_in(session_factory, clock, access="dummy-test-only-newer-access")
    await service.sync_user(alice)
    before = await access_rows(session_factory)

    clock.advance(minutes=1)
    result = await events.on_authorization(*_revoked(GITHUB_USER_ID, received))

    assert result is SyncResult.STALE
    assert await access_rows(session_factory) == before
    assert len(await all_credentials(session_factory)) == 2
    # Both of her logins are still valid.
    assert len(await active_sessions(session_factory)) == 3


async def test_revocation_arriving_at_the_very_moment_of_sign_in_wins(
    session_factory: SessionFactory,
    events: TransactionalSync,
    clock: MovingClock,
) -> None:
    # Taking access away wins a tie, as everywhere in CodeSage.
    await sign_in(session_factory, clock)

    result = await events.on_authorization(*_revoked(GITHUB_USER_ID, clock.now))

    assert result is SyncResult.APPLIED
    assert await all_credentials(session_factory) == []
    assert await active_sessions(session_factory) == []


async def test_revocation_for_a_signed_out_user_still_deletes_the_stored_tokens(
    session_factory: SessionFactory,
    events: TransactionalSync,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    async with session_factory() as session, session.begin():
        from sqlalchemy import text

        await session.execute(
            text("UPDATE sessions SET revoked_at = :now WHERE user_id = :id"),
            {"now": clock.now, "id": user_id},
        )
    clock.advance(hours=1)

    result = await events.on_authorization(*_revoked(GITHUB_USER_ID, clock.now))

    assert result is SyncResult.APPLIED
    assert await all_credentials(session_factory) == []


async def test_after_a_revocation_signing_in_again_starts_clean(
    session_factory: SessionFactory,
    service: AccessSyncService,
    events: TransactionalSync,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    alice, _ = await _two_users_with_access(session_factory, service, github, clock)
    await events.on_authorization(*_revoked(GITHUB_USER_ID, clock.now))
    clock.advance(minutes=10)

    again = await sign_in(session_factory, clock)

    assert again == alice  # the same account, not a second one
    # Signed in, and still nothing visible until GitHub was asked again.
    assert await visible(session_factory, alice, clock.now) == {}
    # At GitHub she now has access to one repository only.
    github.installations = {INSTALLATION_ID: {REPO_A: "read"}}
    assert await service.sync_user(alice) is AccessSyncOutcome.SYNCED
    assert await visible(session_factory, alice, clock.now) == {REPO_A: "read"}


async def test_revocation_that_fails_half_way_changes_nothing(
    session_factory: SessionFactory,
    service: AccessSyncService,
    events: TransactionalSync,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    await _two_users_with_access(session_factory, service, github, clock)
    received_event, payload = _revoked(GITHUB_USER_ID, clock.now)

    class Crash(Exception):
        pass

    with pytest.raises(Crash):
        async with session_factory() as session, session.begin():
            await events.service.on_authorization(session, received_event, payload)
            # What the worker does next (marking the delivery) fails.
            raise Crash

    # All or nothing: tokens, rows and logins are all still there.
    assert len(await all_credentials(session_factory)) == 2
    assert len(await access_rows(session_factory)) == 6
    assert len(await active_sessions(session_factory)) == 2


async def test_other_actions_and_broken_payloads_end_nothing(
    session_factory: SessionFactory,
    events: TransactionalSync,
    clock: MovingClock,
) -> None:
    await sign_in(session_factory, clock)
    received = envelope("github_app_authorization", "revoked", clock.now)

    results = [
        await events.on_authorization(
            envelope("github_app_authorization", "granted", clock.now),
            {"action": "granted", "sender": {"id": GITHUB_USER_ID}},
        ),
        await events.on_authorization(received, {"action": "revoked"}),
        await events.on_authorization(
            received, {"action": "revoked", "sender": {"id": str(GITHUB_USER_ID)}}
        ),
        await events.on_authorization(
            received, {"action": "revoked", "sender": {"id": True}}
        ),
    ]

    assert results == [
        SyncResult.IGNORED_ACTION,
        SyncResult.INVALID_PAYLOAD,
        SyncResult.INVALID_PAYLOAD,
        SyncResult.INVALID_PAYLOAD,
    ]
    assert len(await all_credentials(session_factory)) == 1
    assert len(await active_sessions(session_factory)) == 1


async def test_ending_access_can_spare_logins_made_after_a_point_in_time(
    session_factory: SessionFactory, clock: MovingClock
) -> None:
    user_id = await sign_in(session_factory, clock)
    cutoff = clock.now
    clock.advance(minutes=1)
    await sign_in(session_factory, clock)

    async with session_factory() as session, session.begin():
        ended = await end_github_access(
            session, TEST, user_id, clock.now, logins_until=cutoff
        )

    assert (ended.had_stored_grant, ended.logins_ended) == (True, 1)
    assert ended.changed_anything is True
    (left,) = await active_sessions(session_factory)
    assert left.created_at == clock.now
    # A second call finds nothing more to end.
    async with session_factory() as session, session.begin():
        again = await end_github_access(
            session, TEST, user_id, clock.now, logins_until=cutoff
        )
    assert again.changed_anything is False


async def test_revocation_log_holds_ids_and_counts_only(
    session_factory: SessionFactory,
    service: AccessSyncService,
    events: TransactionalSync,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    await _two_users_with_access(session_factory, service, github, clock)
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    await events.on_authorization(*_revoked(GITHUB_USER_ID, clock.now, "d-9"))

    (line,) = [json.loads(text) for text in buffer.getvalue().splitlines()]
    assert line["event"] == "github_authorization_revoked"
    assert {
        key: line[key]
        for key in (
            "delivery_id",
            "sender_id",
            "result",
            "repositories_removed",
            "logins_ended",
        )
    } == {
        "delivery_id": "d-9",
        "sender_id": GITHUB_USER_ID,
        "result": "applied",
        "repositories_removed": 3,
        "logins_ended": 1,
    }
    logged = buffer.getvalue()
    assert LOGIN_MARKER not in logged
    assert LOGIN_NAME not in logged
    assert "[REDACTED]" not in logged


# --- Installation events take access away, for every user -----------------------------


async def test_uninstall_removes_everybodys_access_through_that_installation(
    session_factory: SessionFactory,
    service: AccessSyncService,
    events: TransactionalSync,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    alice, bob = await _two_users_with_access(session_factory, service, github, clock)

    await events.on_installation(
        envelope("installation", "deleted", at(9)),
        installation_payload("deleted", at(9)),
    )

    # In the same transaction as the event: no sync, no waiting.
    assert await access_rows(session_factory) == {
        (alice, REPO_C): "read",
        (bob, REPO_C): "read",
    }
    # Tokens and logins are untouched: the users did nothing wrong.
    assert len(await all_credentials(session_factory)) == 2
    assert len(await active_sessions(session_factory)) == 2


async def test_suspend_removes_access_and_unsuspend_does_not_bring_it_back(
    session_factory: SessionFactory,
    service: AccessSyncService,
    events: TransactionalSync,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    alice, bob = await _two_users_with_access(session_factory, service, github, clock)

    await events.on_installation(
        envelope("installation", "suspend", at(9)),
        installation_payload("suspend", at(9), suspended_at=at(9)),
    )
    assert {repo for _, repo in await access_rows(session_factory)} == {REPO_C}

    clock.advance(minutes=1)
    await events.on_installation(
        envelope("installation", "unsuspend", at(10)),
        {
            **installation_payload("unsuspend", at(10)),
            "sender": {"id": OTHER_USER},
        },
    )

    # Nobody is handed their old rows back. GitHub is asked again; whoever
    # lifted the suspension is asked about first.
    assert {repo for _, repo in await access_rows(session_factory)} == {REPO_C}
    assert (await user_row(session_factory, alice)).access_sync_requested_at != (
        clock.now
    )
    assert (await user_row(session_factory, bob)).access_sync_requested_at == (
        clock.now
    )
    assert await service.sync_user(bob) is AccessSyncOutcome.SYNCED
    assert (
        len([key for key in await access_rows(session_factory) if key[0] == bob]) == 3
    )


async def test_removed_repositories_lose_their_rows_and_the_others_keep_theirs(
    session_factory: SessionFactory,
    service: AccessSyncService,
    events: TransactionalSync,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    alice, bob = await _two_users_with_access(session_factory, service, github, clock)

    await events.on_installation_repositories(
        envelope("installation_repositories", "removed", at(9)),
        repositories_payload("removed", at(9), REPO_B),
    )

    assert await access_rows(session_factory) == {
        (alice, REPO_A): "admin",
        (alice, REPO_C): "read",
        (bob, REPO_A): "admin",
        (bob, REPO_C): "read",
    }


async def test_late_removal_that_is_older_than_the_grant_removes_no_access(
    session_factory: SessionFactory,
    service: AccessSyncService,
    events: TransactionalSync,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A, minute=10)
    github.grant(INSTALLATION_ID, r701="admin")
    user_id = (await all_users(session_factory))[0].id
    await service.sync_user(user_id)

    # An event from BEFORE the installation was (re)granted, arriving now.
    result = await events.on_installation_repositories(
        envelope("installation_repositories", "removed", at(5)),
        repositories_payload("removed", at(5), REPO_A),
    )

    assert result is SyncResult.STALE
    assert await access_rows(session_factory) == {(user_id, REPO_A): "admin"}


async def test_removal_that_fails_half_way_keeps_the_rows(
    session_factory: SessionFactory,
    service: AccessSyncService,
    github: StubGitHub,
    clock: MovingClock,
) -> None:
    await _two_users_with_access(session_factory, service, github, clock)
    cache = RecordingTokenCache()
    cache.fail = True
    failing = TransactionalSync(session_factory, cache, clock=clock)

    with pytest.raises(ConnectionError):
        await failing.on_installation(
            envelope("installation", "deleted", at(9)),
            installation_payload("deleted", at(9)),
        )

    # The event was rolled back as a whole, the row deletion included. The
    # delivery is tried again later.
    assert len(await access_rows(session_factory)) == 6


# --- Whoever caused a granting event is synced soon -----------------------------------


@pytest.mark.parametrize(
    ("event", "action", "requested"),
    [
        ("installation", "created", True),
        ("installation", "unsuspend", True),
        ("installation", "new_permissions_accepted", True),
        ("installation", "suspend", False),
        ("installation", "deleted", False),
        ("installation_repositories", "added", True),
        ("installation_repositories", "removed", False),
    ],
)
async def test_sender_of_an_event_that_may_grant_more_is_asked_about_soon(
    session_factory: SessionFactory,
    service: AccessSyncService,
    events: TransactionalSync,
    clock: MovingClock,
    event: str,
    action: str,
    requested: bool,
) -> None:
    user_id = await sign_in(session_factory, clock)
    other = await sign_in(session_factory, clock, OTHER_USER)
    await service.sync_user(user_id)
    await service.sync_user(other)
    signed_in_at = clock.now
    clock.advance(minutes=3)
    sender = {"sender": {"id": GITHUB_USER_ID, "login": LOGIN_MARKER}}

    if event == "installation":
        await events.on_installation(
            envelope(event, action, at(1)),
            {**installation_payload(action, at(1), (REPO_A,)), **sender},
        )
    else:
        await events.on_installation_repositories(
            envelope(event, action, at(1)),
            {**repositories_payload(action, at(1), REPO_A), **sender},
        )

    row = await user_row(session_factory, user_id)
    assert row.access_sync_requested_at == (clock.now if requested else signed_in_at)
    # Never anybody else.
    assert (
        await user_row(session_factory, other)
    ).access_sync_requested_at == signed_in_at


@pytest.mark.parametrize(
    "sender",
    [
        {},
        {"sender": None},
        {"sender": {"id": "31337"}},
        {"sender": {"login": "no-id"}},
        {"sender": {"id": 999_999}},
    ],
    ids=["missing", "null", "wrong-type", "no-id", "unknown-account"],
)
async def test_odd_or_unknown_sender_never_stops_the_installation_event(
    session_factory: SessionFactory,
    events: TransactionalSync,
    clock: MovingClock,
    sender: dict[str, Any],
) -> None:
    user_id = await sign_in(session_factory, clock)
    signed_in_at = clock.now
    clock.advance(minutes=3)

    result = await events.on_installation(
        envelope("installation", "created", at(1)),
        {**installation_payload("created", at(1), (REPO_A,)), **sender},
    )

    assert result is SyncResult.APPLIED
    assert (
        await user_row(session_factory, user_id)
    ).access_sync_requested_at == signed_in_at


# --- Really at the same time ----------------------------------------------------------


async def test_events_syncs_and_sign_ins_of_one_user_at_once_never_deadlock(
    committing_sessions: SessionFactory, clock: MovingClock
) -> None:
    # Everything that touches one user locks in the same order: the user,
    # then tokens, then installations. This runs all of it at once, many
    # times. A deadlock would show up as an error from PostgreSQL.
    github = StubGitHub().grant(INSTALLATION_ID, r701="admin", r702="write")
    service = sync_service(committing_sessions, github, StubOAuth(), clock)
    events = installer(committing_sessions, clock)
    user_id = await sign_in(committing_sessions, clock)
    await install(committing_sessions, clock, REPO_A, REPO_B)
    sender = {"sender": {"id": GITHUB_USER_ID}}

    for round_number in range(8):
        minute = 10 + round_number
        results = await asyncio.wait_for(
            both(
                service.sync_user(user_id),
                events.on_installation_repositories(
                    envelope("installation_repositories", "added", at(minute)),
                    {**repositories_payload("added", at(minute), REPO_C), **sender},
                ),
                sign_in(committing_sessions, clock),
                service.sync_user(user_id),
                events.on_installation(
                    envelope("installation", "new_permissions_accepted", at(minute)),
                    {
                        **installation_payload("new_permissions_accepted", at(minute)),
                        **sender,
                    },
                ),
                service.tokens.access_token_for(user_id, force_refresh=True),
            ),
            timeout=30,
        )
        assert [r for r in results if isinstance(r, Exception)] == []
        clock.advance(seconds=1)

    # And the state is still one a single sync can put right.
    clock.advance(seconds=1)
    assert await service.sync_user(user_id) is AccessSyncOutcome.SYNCED
    assert await access_rows(committing_sessions) == {
        (user_id, REPO_A): "admin",
        (user_id, REPO_B): "write",
    }
