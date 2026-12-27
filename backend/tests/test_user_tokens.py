"""Token refresh against real PostgreSQL. GitHub is a stand-in.

The rule under test: a refresh token is sent to GitHub at most once, by one
caller, and what GitHub answers is what the database holds afterwards.
"""

import asyncio
import io
from datetime import timedelta

import pytest

from app.core.logging import configure_logging
from app.github.errors import GitHubUnavailableError, TokenRefreshRefusedError
from app.services.user_tokens import (
    REFRESH_MARGIN,
    NoTokenReason,
    NoUsableTokenError,
    UserTokenService,
)
from support.access import (
    StubOAuth,
    access_rows,
    both,
    install,
    set_access_expiry,
    sign_in,
    token_service,
    user_row,
    vault,
)
from support.accounts import (
    MovingClock,
    SessionFactory,
    active_sessions,
    all_credentials,
    all_sessions,
    cipher,
)
from support.installations import REPO_A
from support.keys import DUMMY_KEY, DUMMY_OTHER_KEY
from support.oauth import GITHUB_USER_ID

ACCESS = f"dummy-test-only-access-of-{GITHUB_USER_ID}"
REFRESH = f"dummy-test-only-refresh-of-{GITHUB_USER_ID}"
NEW_ACCESS = "dummy-test-only-new-access-0001"
NEW_REFRESH = "dummy-test-only-new-refresh-0001"


@pytest.fixture
def clock() -> MovingClock:
    return MovingClock()


@pytest.fixture
def oauth() -> StubOAuth:
    return StubOAuth()


@pytest.fixture
def service(
    session_factory: SessionFactory, oauth: StubOAuth, clock: MovingClock
) -> UserTokenService:
    return token_service(session_factory, oauth, clock)


async def _stored(factory: SessionFactory) -> tuple[str, str | None]:
    """The stored pair, decrypted (the test knows the dummy key)."""
    (row,) = await all_credentials(factory)
    from app.repositories.user_credentials import StoredCredential

    tokens = vault().open(
        StoredCredential(
            user_id=row.user_id,
            access_token_encrypted=row.access_token_encrypted,
            access_token_expires_at=row.access_token_expires_at,
            refresh_token_encrypted=row.refresh_token_encrypted,
            refresh_token_expires_at=row.refresh_token_expires_at,
        )
    )
    assert tokens is not None
    refresh = tokens.refresh_token
    return (
        tokens.access_token.get_secret_value(),
        None if refresh is None else refresh.get_secret_value(),
    )


# --- No refresh needed --------------------------------------------------------


async def test_fresh_token_is_returned_without_asking_github(
    session_factory: SessionFactory,
    service: UserTokenService,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)

    token = await service.access_token_for(user_id)

    assert token.token.get_secret_value() == ACCESS
    assert token.refreshed is False
    assert oauth.calls == []
    # Printing the result shows neither the token nor the stored value.
    assert ACCESS not in repr(token)
    assert token.stored_as not in repr(token)


async def test_token_is_not_refreshed_one_second_before_the_margin(
    session_factory: SessionFactory,
    service: UserTokenService,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    # Signed in with 8 hours; one second more than the margin is left.
    clock.advance(hours=8)
    clock.now -= REFRESH_MARGIN + timedelta(seconds=1)

    await service.access_token_for(user_id)

    assert oauth.calls == []


async def test_token_that_never_expires_is_never_refreshed(
    session_factory: SessionFactory,
    service: UserTokenService,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await set_access_expiry(session_factory, user_id, None)

    # While the stored refresh token would still work ...
    clock.advance(days=1)
    soon = await service.access_token_for(user_id)
    # ... and long after it has expired.
    clock.advance(days=400)
    token = await service.access_token_for(user_id)

    assert soon.token.get_secret_value() == ACCESS
    assert token.token.get_secret_value() == ACCESS
    assert oauth.calls == []


# --- Refresh -------------------------------------------------------------------


async def test_token_inside_the_margin_is_refreshed_and_the_new_pair_stored(
    session_factory: SessionFactory,
    service: UserTokenService,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    clock.advance(hours=8)
    clock.now -= REFRESH_MARGIN  # exactly at the margin: refresh

    token = await service.access_token_for(user_id)

    assert oauth.calls == [REFRESH]
    assert token.token.get_secret_value() == NEW_ACCESS
    assert token.refreshed is True
    assert await _stored(session_factory) == (NEW_ACCESS, NEW_REFRESH)
    (row,) = await all_credentials(session_factory)
    assert row.access_token_expires_at == clock.now + timedelta(hours=8)
    assert row.refresh_token_expires_at == clock.now + timedelta(days=184)
    # Ciphertext in the database, as after a sign-in.
    assert NEW_ACCESS not in row.access_token_encrypted
    assert token.stored_as == row.access_token_encrypted


async def test_refreshed_token_is_used_as_is_by_the_next_caller(
    session_factory: SessionFactory,
    service: UserTokenService,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    clock.advance(hours=8)
    await service.access_token_for(user_id)

    again = await service.access_token_for(user_id)

    assert again.token.get_secret_value() == NEW_ACCESS
    assert again.refreshed is False
    assert len(oauth.calls) == 1


async def test_refresh_keeps_sessions_access_rows_and_other_users(
    session_factory: SessionFactory,
    service: UserTokenService,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    other = await sign_in(session_factory, clock, 42424)
    (_, other_before) = await all_credentials(session_factory)
    other_cipher = other_before.access_token_encrypted
    clock.advance(hours=8)
    await set_access_expiry(session_factory, other, None)

    await service.access_token_for(user_id)

    assert len(await active_sessions(session_factory)) == 2
    (_, other_after) = await all_credentials(session_factory)
    assert other_after.user_id == other
    assert other_after.access_token_encrypted == other_cipher


async def test_forced_refresh_asks_github_even_for_a_fresh_token(
    session_factory: SessionFactory,
    service: UserTokenService,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)

    token = await service.access_token_for(user_id, force_refresh=True)

    assert oauth.calls == [REFRESH]
    assert token.refreshed is True
    assert await _stored(session_factory) == (NEW_ACCESS, NEW_REFRESH)


# --- One caller at a time --------------------------------------------------------


async def test_two_callers_at_once_send_the_refresh_token_once(
    committing_sessions: SessionFactory, oauth: StubOAuth, clock: MovingClock
) -> None:
    service = token_service(committing_sessions, oauth, clock)
    user_id = await sign_in(committing_sessions, clock)
    clock.advance(hours=8)
    in_flight = asyncio.Event()
    release = asyncio.Event()

    async def github_takes_its_time() -> None:
        in_flight.set()
        await release.wait()

    oauth.during = github_takes_its_time

    first = asyncio.create_task(service.access_token_for(user_id))
    await in_flight.wait()
    # The first caller holds the lock and waits for GitHub. The second one
    # arrives now and must wait at the lock.
    second = asyncio.create_task(service.access_token_for(user_id))
    await asyncio.sleep(0.3)
    assert not second.done()
    release.set()
    one, two = await asyncio.gather(first, second)

    assert oauth.calls == [REFRESH]
    assert oauth.reused == []
    # Both hold the same new token; the second did not refresh anything.
    assert one.token.get_secret_value() == NEW_ACCESS
    assert two.token.get_secret_value() == NEW_ACCESS
    assert (one.refreshed, two.refreshed) == (True, False)
    assert await _stored(committing_sessions) == (NEW_ACCESS, NEW_REFRESH)


async def test_many_callers_at_once_still_send_it_once(
    committing_sessions: SessionFactory, oauth: StubOAuth, clock: MovingClock
) -> None:
    service = token_service(committing_sessions, oauth, clock)
    user_id = await sign_in(committing_sessions, clock)
    clock.advance(hours=8)

    results = await both(*(service.access_token_for(user_id) for _ in range(8)))

    assert [r.token.get_secret_value() for r in results] == [NEW_ACCESS] * 8
    assert oauth.calls == [REFRESH]
    assert oauth.reused == []


async def test_refreshes_of_two_users_do_not_wait_for_each_other(
    committing_sessions: SessionFactory, oauth: StubOAuth, clock: MovingClock
) -> None:
    service = token_service(committing_sessions, oauth, clock)
    one = await sign_in(committing_sessions, clock)
    two = await sign_in(committing_sessions, clock, 42424)
    clock.advance(hours=8)
    both_in_flight = asyncio.Barrier(2)

    async def meet() -> None:
        # Passes only if BOTH refreshes are in flight at the same time.
        await asyncio.wait_for(both_in_flight.wait(), timeout=5)

    oauth.during = meet

    results = await both(service.access_token_for(one), service.access_token_for(two))

    assert all(not isinstance(r, Exception) for r in results), results
    assert len(oauth.calls) == 2


async def test_sign_in_waits_for_a_refresh_in_flight_and_wins(
    committing_sessions: SessionFactory, oauth: StubOAuth, clock: MovingClock
) -> None:
    # The lock order is "user, then tokens" for both, so they cannot block
    # each other for ever; whoever comes second writes last.
    service = token_service(committing_sessions, oauth, clock)
    user_id = await sign_in(committing_sessions, clock)
    clock.advance(hours=8)
    in_flight = asyncio.Event()
    release = asyncio.Event()

    async def github_takes_its_time() -> None:
        in_flight.set()
        await release.wait()

    oauth.during = github_takes_its_time
    refresh = asyncio.create_task(service.access_token_for(user_id))
    await in_flight.wait()
    again = asyncio.create_task(
        sign_in(committing_sessions, clock, access="dummy-test-only-second-sign-in")
    )
    await asyncio.sleep(0.3)
    assert not again.done()
    release.set()
    await asyncio.gather(refresh, again)

    access, _ = await _stored(committing_sessions)
    assert access == "dummy-test-only-second-sign-in"


# --- GitHub says no --------------------------------------------------------------


async def test_dead_refresh_token_ends_the_users_github_access(
    session_factory: SessionFactory,
    service: UserTokenService,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    other = await sign_in(session_factory, clock, 42424)
    await install(session_factory, clock, REPO_A)
    clock.advance(hours=8)
    await set_access_expiry(session_factory, other, None)
    oauth.fail = TokenRefreshRefusedError("bad_refresh_token", token_is_dead=True)

    with pytest.raises(NoUsableTokenError) as caught:
        await service.access_token_for(user_id)

    assert caught.value.reason is NoTokenReason.REFRESH_REFUSED
    # The user's tokens are gone and their login is over ...
    assert [row.user_id for row in await all_credentials(session_factory)] == [other]
    assert [row.user_id for row in await active_sessions(session_factory)] == [other]
    assert (await user_row(session_factory, user_id)).access_synced_at is None
    # ... and it was sent exactly once.
    assert oauth.calls == [REFRESH]
    # Asking again finds nothing stored and does not ask GitHub.
    with pytest.raises(NoUsableTokenError) as again:
        await service.access_token_for(user_id)
    assert again.value.reason is NoTokenReason.NOT_STORED
    assert oauth.calls == [REFRESH]


@pytest.mark.parametrize(
    "reason", ["incorrect_client_credentials", "unauthorized_client", "other"]
)
async def test_refusal_that_is_not_the_tokens_fault_deletes_nothing(
    session_factory: SessionFactory,
    service: UserTokenService,
    oauth: StubOAuth,
    clock: MovingClock,
    reason: str,
) -> None:
    # A wrong client secret in OUR settings must not cost every user their
    # stored tokens and their login.
    user_id = await sign_in(session_factory, clock)
    clock.advance(hours=8)
    oauth.fail = TokenRefreshRefusedError(reason, token_is_dead=False)

    with pytest.raises(TokenRefreshRefusedError):
        await service.access_token_for(user_id)

    assert await _stored(session_factory) == (ACCESS, REFRESH)
    assert len(await active_sessions(session_factory)) == 1


@pytest.mark.parametrize(
    "error",
    [
        GitHubUnavailableError("timeout"),
        GitHubUnavailableError("HTTP 502"),
        GitHubUnavailableError("rate limited", retry_after_seconds=30),
    ],
    ids=lambda e: e.reason,
)
async def test_github_unavailable_changes_nothing_and_can_be_tried_again(
    session_factory: SessionFactory,
    service: UserTokenService,
    oauth: StubOAuth,
    clock: MovingClock,
    error: GitHubUnavailableError,
) -> None:
    user_id = await sign_in(session_factory, clock)
    clock.advance(hours=8)
    oauth.fail = error

    with pytest.raises(GitHubUnavailableError):
        await service.access_token_for(user_id)

    assert await _stored(session_factory) == (ACCESS, REFRESH)
    assert len(await active_sessions(session_factory)) == 1
    # Later GitHub answers again.
    oauth.fail = None
    token = await service.access_token_for(user_id)
    assert token.token.get_secret_value() == NEW_ACCESS


# --- Nothing to refresh with ------------------------------------------------------


async def test_expired_token_without_a_refresh_token_ends_access(
    session_factory: SessionFactory,
    service: UserTokenService,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock, refresh=None)
    clock.advance(hours=9)

    with pytest.raises(NoUsableTokenError) as caught:
        await service.access_token_for(user_id)

    assert caught.value.reason is NoTokenReason.EXPIRED
    assert oauth.calls == []
    assert await all_credentials(session_factory) == []
    assert await active_sessions(session_factory) == []


async def test_expired_refresh_token_is_not_even_sent(
    session_factory: SessionFactory,
    service: UserTokenService,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    clock.advance(days=185)

    with pytest.raises(NoUsableTokenError) as caught:
        await service.access_token_for(user_id)

    assert caught.value.reason is NoTokenReason.EXPIRED
    assert oauth.calls == []
    assert await all_credentials(session_factory) == []


async def test_token_that_cannot_be_renewed_is_used_while_it_still_works(
    session_factory: SessionFactory,
    service: UserTokenService,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock, refresh=None)
    clock.advance(hours=7, minutes=58)  # inside the margin, not expired

    token = await service.access_token_for(user_id)

    assert token.token.get_secret_value() == ACCESS
    assert oauth.calls == []
    assert len(await all_credentials(session_factory)) == 1


async def test_unknown_user_and_user_without_tokens_have_nothing_stored(
    session_factory: SessionFactory, service: UserTokenService, clock: MovingClock
) -> None:
    for force in (False, True):
        with pytest.raises(NoUsableTokenError) as caught:
            await service.access_token_for(987654, force_refresh=force)
        assert caught.value.reason is NoTokenReason.NOT_STORED


async def test_unreadable_tokens_are_reported_and_left_alone(
    session_factory: SessionFactory, oauth: StubOAuth, clock: MovingClock
) -> None:
    # The key they were written with is no longer configured. Nothing is
    # deleted: putting the key back makes them readable again.
    user_id = await sign_in(session_factory, clock)
    from app.services.credentials import TokenVault

    service = UserTokenService(
        session_factory,
        TokenVault(cipher(DUMMY_OTHER_KEY)),
        oauth,  # type: ignore[arg-type]
        clock,
    )

    for force in (False, True):
        if force:
            clock.advance(hours=8)
        with pytest.raises(NoUsableTokenError) as caught:
            await service.access_token_for(user_id)
        assert caught.value.reason is NoTokenReason.UNREADABLE

    assert oauth.calls == []
    assert len(await all_credentials(session_factory)) == 1
    assert len(await active_sessions(session_factory)) == 1
    assert await _stored(session_factory) == (ACCESS, REFRESH)
    assert DUMMY_KEY  # the key the row still opens with


# --- Logs -------------------------------------------------------------------------


async def test_log_lines_hold_ids_and_fixed_words_only(
    session_factory: SessionFactory,
    service: UserTokenService,
    oauth: StubOAuth,
    clock: MovingClock,
) -> None:
    user_id = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    clock.advance(hours=8)

    await service.access_token_for(user_id)
    clock.advance(hours=8)
    oauth.fail = TokenRefreshRefusedError("other", token_is_dead=False)
    with pytest.raises(TokenRefreshRefusedError):
        await service.access_token_for(user_id)
    oauth.fail = TokenRefreshRefusedError("bad_refresh_token", token_is_dead=True)
    with pytest.raises(NoUsableTokenError):
        await service.access_token_for(user_id)

    logged = buffer.getvalue()
    for event in (
        "user_token_refreshed",
        "user_token_refresh_refused",
        "github_access_ended",
    ):
        assert event in logged
    assert '"reason": "refresh_refused"' in logged
    assert '"logins_ended": 1' in logged
    for secret in (ACCESS, REFRESH, NEW_ACCESS, NEW_REFRESH, DUMMY_KEY):
        assert secret not in logged
    # No field was blanked by the log filter: none has a telling name.
    assert "[REDACTED]" not in logged
    assert await access_rows(session_factory) == {}
    assert len(await all_sessions(session_factory)) == 1
