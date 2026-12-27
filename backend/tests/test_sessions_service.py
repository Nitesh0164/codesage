"""Sessions after sign-in: authentication, time limits, sign-out, clean-up.

Against the real test PostgreSQL, with a clock the tests move by hand.
"""

import asyncio
import io
import json
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from app.auth.session_tokens import csrf_token_for, new_session_token
from app.core.errors import ServiceUnavailableError
from app.core.logging import configure_logging
from app.services.accounts import LoginRecorder
from app.services.sessions import (
    KEEP_ENDED_FOR,
    TOUCH_INTERVAL,
    SessionService,
    SignedInUser,
)
from support.accounts import (
    IDLE,
    MAX_AGE,
    OTHER_GITHUB_USER_ID,
    OTHER_LOGIN_NAME,
    MovingClock,
    SessionFactory,
    all_credentials,
    all_sessions,
    all_users,
    github_user,
    recorder,
    user_tokens,
)
from support.oauth import GITHUB_USER_ID, LOGIN_NAME, NOW


@pytest.fixture
def clock() -> MovingClock:
    return MovingClock()


@pytest.fixture
def sign_in(session_factory: SessionFactory, clock: MovingClock) -> LoginRecorder:
    return recorder(session_factory, clock)


@pytest.fixture
def service(session_factory: SessionFactory, clock: MovingClock) -> SessionService:
    return SessionService(session_factory, idle=IDLE, clock=clock)


class NoDatabase:
    """A session factory that must not be used."""

    def __init__(self, problem: Exception | None = None) -> None:
        self.calls = 0
        self._problem = problem

    def __call__(self) -> Any:
        self.calls += 1
        raise self._problem or AssertionError("the database must not be asked")


# --- Authentication ----------------------------------------------------------------


async def test_valid_session_is_its_user(
    session_factory: SessionFactory, sign_in: LoginRecorder, service: SessionService
) -> None:
    granted = await sign_in(github_user(), user_tokens(), None)

    user = await service.authenticate(granted.token)

    (row,) = await all_users(session_factory)
    assert user == SignedInUser(
        user_id=row.id,
        github_user_id=GITHUB_USER_ID,
        login=LOGIN_NAME,
        name="Octo Cat",
        avatar_url="https://avatars.githubusercontent.com/u/31337?v=4",
        session_expires_at=NOW + MAX_AGE,
        csrf_token=csrf_token_for(granted.token),
    )


async def test_signed_in_user_does_not_print_its_csrf_token(
    sign_in: LoginRecorder, service: SessionService
) -> None:
    granted = await sign_in(github_user(), user_tokens(), None)

    user = await service.authenticate(granted.token)

    assert user is not None
    assert user.csrf_token not in repr(user)
    assert granted.token not in repr(user)


@pytest.mark.parametrize(
    "token",
    [None, "", "short", "x" * 42, "x" * 44, "x" * 42 + "!", "é" * 43, "x" * 100_000],
)
async def test_missing_or_malformed_cookie_costs_no_query(token: str | None) -> None:
    database = NoDatabase()
    service = SessionService(database, idle=IDLE)  # type: ignore[arg-type]

    assert await service.authenticate(token) is None
    assert await service.sign_out(token) is False
    assert database.calls == 0


async def test_unknown_token_is_nobody(
    sign_in: LoginRecorder, service: SessionService
) -> None:
    await sign_in(github_user(), user_tokens(), None)

    assert await service.authenticate(new_session_token()) is None


async def test_each_session_resolves_to_its_own_user(
    sign_in: LoginRecorder, service: SessionService
) -> None:
    first = await sign_in(github_user(), user_tokens(), None)
    second = await sign_in(
        github_user(OTHER_GITHUB_USER_ID, OTHER_LOGIN_NAME), user_tokens(), None
    )

    one = await service.authenticate(first.token)
    two = await service.authenticate(second.token)

    assert one is not None
    assert two is not None
    assert (one.github_user_id, two.github_user_id) == (
        GITHUB_USER_ID,
        OTHER_GITHUB_USER_ID,
    )
    assert one.user_id != two.user_id
    assert one.csrf_token != two.csrf_token


async def test_user_labels_are_read_fresh_on_every_request(
    sign_in: LoginRecorder, service: SessionService
) -> None:
    granted = await sign_in(github_user(), user_tokens(), None)
    # The same person signs in again elsewhere, renamed at GitHub.
    await sign_in(github_user(login="renamed-octo"), user_tokens(), None)

    user = await service.authenticate(granted.token)

    assert user is not None
    assert user.login == "renamed-octo"


# --- Time limits -------------------------------------------------------------------


async def test_session_ends_at_its_maximum_age_however_busy(
    sign_in: LoginRecorder, service: SessionService, clock: MovingClock
) -> None:
    granted = await sign_in(github_user(), user_tokens(), None)

    # Used every six hours for a week: never idle.
    for _ in range(27):
        clock.advance(hours=6)
        assert await service.authenticate(granted.token) is not None
    clock.advance(hours=6)
    # Seven days after sign-in, to the second.
    assert clock.now == NOW + MAX_AGE

    assert await service.authenticate(granted.token) is None


async def test_session_ends_when_it_was_not_used_for_too_long(
    sign_in: LoginRecorder, service: SessionService, clock: MovingClock
) -> None:
    granted = await sign_in(github_user(), user_tokens(), None)

    clock.advance(hours=23, minutes=59)
    assert await service.authenticate(granted.token) is not None
    # That use counts: the idle time starts again.
    clock.advance(hours=23, minutes=59)
    assert await service.authenticate(granted.token) is not None
    clock.advance(hours=24)

    assert await service.authenticate(granted.token) is None


async def test_idle_session_stays_ended(
    sign_in: LoginRecorder, service: SessionService, clock: MovingClock
) -> None:
    granted = await sign_in(github_user(), user_tokens(), None)
    clock.advance(hours=25)

    for _ in range(3):
        # A refused request must not count as "used".
        assert await service.authenticate(granted.token) is None
        clock.advance(minutes=10)


async def test_last_use_is_written_at_most_once_per_interval(
    session_factory: SessionFactory,
    sign_in: LoginRecorder,
    service: SessionService,
    clock: MovingClock,
) -> None:
    granted = await sign_in(github_user(), user_tokens(), None)

    async def last_seen() -> Any:
        return (await all_sessions(session_factory))[0].last_seen_at

    # Many requests within the interval: nothing is written.
    for _ in range(5):
        clock.advance(seconds=50)
        await service.authenticate(granted.token)
    assert await last_seen() == NOW

    clock.advance(minutes=2)
    assert clock.now - NOW > TOUCH_INTERVAL
    await service.authenticate(granted.token)
    written = clock.now
    assert await last_seen() == written

    # And then not again until the next interval has passed.
    clock.advance(minutes=4)
    await service.authenticate(granted.token)
    assert await last_seen() == written


async def test_many_requests_at_once_authenticate_and_write_once(
    committing_sessions: SessionFactory,
) -> None:
    clock = MovingClock()
    granted = await recorder(committing_sessions, clock)(
        github_user(), user_tokens(), None
    )
    service = SessionService(committing_sessions, idle=IDLE, clock=clock)
    clock.advance(minutes=30)

    users = await asyncio.gather(
        *(service.authenticate(granted.token) for _ in range(12))
    )

    assert all(user is not None for user in users)
    (row,) = await all_sessions(committing_sessions)
    assert row.last_seen_at == clock.now


# --- Sign-out ----------------------------------------------------------------------


async def test_sign_out_ends_the_session_at_once(
    session_factory: SessionFactory,
    sign_in: LoginRecorder,
    service: SessionService,
    clock: MovingClock,
) -> None:
    granted = await sign_in(github_user(), user_tokens(), None)
    clock.advance(minutes=1)

    assert await service.sign_out(granted.token) is True

    # The very next request with the old cookie is refused.
    assert await service.authenticate(granted.token) is None
    (row,) = await all_sessions(session_factory)
    assert row.revoked_at == clock.now
    # Signing out twice is harmless and says so.
    assert await service.sign_out(granted.token) is False
    assert (await all_sessions(session_factory))[0].revoked_at == row.revoked_at


async def test_sign_out_ends_only_this_session(
    sign_in: LoginRecorder, service: SessionService
) -> None:
    laptop = await sign_in(github_user(), user_tokens(), None)
    phone = await sign_in(github_user(), user_tokens(), None)
    other = await sign_in(
        github_user(OTHER_GITHUB_USER_ID, OTHER_LOGIN_NAME), user_tokens(), None
    )

    await service.sign_out(laptop.token)

    assert await service.authenticate(laptop.token) is None
    assert await service.authenticate(phone.token) is not None
    assert await service.authenticate(other.token) is not None


async def test_sign_out_keeps_the_user_and_the_stored_tokens(
    session_factory: SessionFactory, sign_in: LoginRecorder, service: SessionService
) -> None:
    granted = await sign_in(github_user(), user_tokens(), None)

    await service.sign_out(granted.token)

    # The background access sync works for a user whether or not a browser
    # is signed in.
    assert len(await all_users(session_factory)) == 1
    assert len(await all_credentials(session_factory)) == 1


async def test_sign_out_of_an_unknown_token_changes_nothing(
    session_factory: SessionFactory, sign_in: LoginRecorder, service: SessionService
) -> None:
    granted = await sign_in(github_user(), user_tokens(), None)

    assert await service.sign_out(new_session_token()) is False

    assert await service.authenticate(granted.token) is not None
    assert (await all_sessions(session_factory))[0].revoked_at is None


async def test_sign_out_is_logged_by_user_id_only(
    sign_in: LoginRecorder, service: SessionService, session_factory: SessionFactory
) -> None:
    granted = await sign_in(github_user(), user_tokens(), None)
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    await service.sign_out(granted.token)
    await service.sign_out(granted.token)

    (event,) = (json.loads(line) for line in buffer.getvalue().splitlines())
    (user,) = await all_users(session_factory)
    assert (event["event"], event["user_id"]) == ("user_signed_out", user.id)
    assert granted.token not in buffer.getvalue()
    assert LOGIN_NAME not in buffer.getvalue()


# --- When the database cannot be asked ----------------------------------------------


@pytest.mark.parametrize(
    "problem",
    [
        OperationalError("SELECT secret-statement", {}, Exception("driver detail")),
        ConnectionRefusedError("10.0.0.5:5432"),
        TimeoutError(),
    ],
)
async def test_unreachable_database_is_503_not_signed_out(problem: Exception) -> None:
    service = SessionService(NoDatabase(problem), idle=IDLE)  # type: ignore[arg-type]
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    with pytest.raises(ServiceUnavailableError) as caught:
        await service.authenticate(new_session_token())

    # A short outage must not look like "your session has expired".
    assert caught.value.status_code == 503
    # Nothing of the driver's message travels along or is logged.
    assert caught.value.__context__ is None
    (event,) = (json.loads(line) for line in buffer.getvalue().splitlines())
    assert event["event"] == "session_check_unavailable"
    assert event["error_type"] == type(problem).__name__
    for detail in ("secret-statement", "driver detail", "10.0.0.5"):
        assert detail not in buffer.getvalue()
        assert detail not in str(caught.value)


# --- Clean-up ----------------------------------------------------------------------


async def test_purge_deletes_only_sessions_that_ended_long_ago(
    session_factory: SessionFactory,
    sign_in: LoginRecorder,
    service: SessionService,
    clock: MovingClock,
) -> None:
    signed_out = await sign_in(github_user(), user_tokens(), None)
    expired = await sign_in(github_user(), user_tokens(), None)
    await service.sign_out(signed_out.token)
    clock.advance(days=6)
    fresh = await sign_in(github_user(), user_tokens(), None)
    recently_out = await sign_in(github_user(), user_tokens(), None)
    await service.sign_out(recently_out.token)

    # Six days after the first sign-out: nothing is old enough yet.
    assert await service.purge() == 0
    assert len(await all_sessions(session_factory)) == 4

    clock.advance(days=1, minutes=1)
    # `signed_out` was revoked more than seven days ago. `expired` ended
    # seven days after sign-in, which is only a minute ago.
    assert await service.purge() == 1
    assert len(await all_sessions(session_factory)) == 3

    clock.advance(days=KEEP_ENDED_FOR.days)
    # Now `expired` has been over for a week too, and so has the sign-out
    # of `recently_out`. `fresh` expired only a day ago: it stays.
    assert await service.purge() == 2
    (left,) = await all_sessions(session_factory)
    assert await service.authenticate(fresh.token) is None
    assert left.revoked_at is None
    assert await service.authenticate(expired.token) is None
    # Users and their tokens are never touched by the clean-up.
    assert len(await all_users(session_factory)) == 1
    assert len(await all_credentials(session_factory)) == 1


async def test_purge_never_deletes_a_valid_session(
    session_factory: SessionFactory,
    sign_in: LoginRecorder,
    service: SessionService,
    clock: MovingClock,
) -> None:
    granted = await sign_in(github_user(), user_tokens(), None)
    clock.advance(days=6, hours=23)

    assert await service.purge() == 0
    assert len(await all_sessions(session_factory)) == 1
    # Kept alive by use within the idle limit? No: not used for 6 days.
    assert await service.authenticate(granted.token) is None
