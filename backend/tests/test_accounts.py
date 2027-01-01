"""What a confirmed sign-in writes to the database, in one transaction.

Against the real test PostgreSQL. The tests about concurrency use sessions
that really commit, each on its own connection.
"""

import ast
import asyncio
import inspect
import io
import json
import textwrap
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.auth.session_tokens import is_well_formed, session_token_hash
from app.auth.token_cipher import TokenPurpose
from app.core.logging import configure_logging
from app.repositories import repo_access as access_queries
from app.repositories import sessions as session_queries
from app.repositories import user_credentials as credential_queries
from app.repositories import users as user_queries
from app.repositories.app_settings import new_users_allowed
from app.services.accounts import MAX_SESSIONS_PER_USER, SIGN_IN, LoginRecorder
from app.services.login import SignupsClosedError
from support.accounts import (
    MAX_AGE,
    OTHER_GITHUB_USER_ID,
    OTHER_LOGIN_NAME,
    MovingClock,
    SessionFactory,
    active_sessions,
    all_credentials,
    all_sessions,
    all_users,
    cipher,
    database_dump,
    github_user,
    recorder,
    user_tokens,
)
from support.keys import DUMMY_KEY
from support.oauth import (
    DUMMY_ACCESS,
    DUMMY_REFRESH,
    GITHUB_USER_ID,
    LOGIN_NAME,
    NOW,
)


@pytest.fixture
def clock() -> MovingClock:
    return MovingClock()


@pytest.fixture
def sign_in(session_factory: SessionFactory, clock: MovingClock) -> LoginRecorder:
    return recorder(session_factory, clock)


# --- One sign-in ---------------------------------------------------------------------


async def test_first_sign_in_creates_user_tokens_and_session(
    session_factory: SessionFactory, sign_in: LoginRecorder
) -> None:
    granted = await sign_in(github_user(), user_tokens(), None)

    (user,) = await all_users(session_factory)
    assert (user.github_user_id, user.github_login) == (GITHUB_USER_ID, LOGIN_NAME)
    assert (user.name, user.last_login_at) == ("Octo Cat", NOW)
    (credential,) = await all_credentials(session_factory)
    assert credential.user_id == user.id
    assert credential.access_token_expires_at == NOW + timedelta(hours=8)
    assert credential.refresh_token_expires_at == NOW + timedelta(days=184)
    (session,) = await all_sessions(session_factory)
    assert session.user_id == user.id
    assert (session.created_at, session.last_seen_at) == (NOW, NOW)
    assert session.expires_at == NOW + MAX_AGE
    assert session.revoked_at is None
    # What goes into the cookie: a fresh random token and its lifetime.
    assert is_well_formed(granted.token)
    assert granted.max_age_seconds == int(MAX_AGE.total_seconds())
    assert session.token_sha256 == session_token_hash(granted.token)


async def test_database_holds_no_token_in_the_clear(
    session_factory: SessionFactory, sign_in: LoginRecorder
) -> None:
    granted = await sign_in(github_user(), user_tokens(), None)

    dump = await database_dump(session_factory)
    # A copy of the database contains neither GitHub token nor the session
    # token, in no column and in no encoding.
    for secret in (DUMMY_ACCESS, DUMMY_REFRESH, granted.token):
        assert secret not in dump
        assert secret.encode().hex() not in dump
    # (The dump does see what IS stored in the clear.)
    assert LOGIN_NAME in dump


async def test_stored_tokens_can_be_read_back_with_the_key_only(
    session_factory: SessionFactory, sign_in: LoginRecorder
) -> None:
    await sign_in(github_user(), user_tokens(), None)

    (credential,) = await all_credentials(session_factory)
    opened = cipher(DUMMY_KEY).decrypt(
        credential.access_token_encrypted,
        user_id=credential.user_id,
        purpose=TokenPurpose.ACCESS,
    )
    assert opened == DUMMY_ACCESS
    assert credential.refresh_token_encrypted is not None
    assert (
        cipher(DUMMY_KEY).decrypt(
            credential.refresh_token_encrypted,
            user_id=credential.user_id,
            purpose=TokenPurpose.REFRESH,
        )
        == DUMMY_REFRESH
    )


async def test_sign_in_without_refresh_token_stores_none(
    session_factory: SessionFactory, sign_in: LoginRecorder
) -> None:
    await sign_in(github_user(), user_tokens(refresh=None), None)

    (credential,) = await all_credentials(session_factory)
    assert credential.refresh_token_encrypted is None
    assert credential.refresh_token_expires_at is None


async def test_no_email_and_no_extra_profile_data_is_stored(
    session_factory: SessionFactory, sign_in: LoginRecorder
) -> None:
    await sign_in(github_user(), user_tokens(), None)

    async with session_factory() as session:
        columns = (
            await session.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'users'"
                )
            )
        ).scalars()
        assert set(columns) == {
            "id",
            "github_user_id",
            "github_login",
            "name",
            "avatar_url",
            "last_login_at",
            # Three times of the access sync (Phase 2.3). No personal data.
            "access_synced_at",
            "access_sync_requested_at",
            "access_sync_retry_at",
            "created_at",
            "updated_at",
        }


# --- Signing in again -----------------------------------------------------------------


async def test_second_sign_in_updates_the_same_user(
    session_factory: SessionFactory, sign_in: LoginRecorder, clock: MovingClock
) -> None:
    await sign_in(github_user(), user_tokens(), None)
    (before,) = await all_users(session_factory)
    clock.advance(hours=3)

    # The account was renamed at GitHub in the meantime. Same number.
    await sign_in(
        github_user(login="renamed-octo", name=None, avatar_url=None),
        user_tokens(access="dummy-test-only-second-access", now=clock.now),
        None,
    )

    (after,) = await all_users(session_factory)
    assert after.id == before.id
    assert (after.github_login, after.name, after.avatar_url) == (
        "renamed-octo",
        None,
        None,
    )
    assert after.last_login_at == NOW + timedelta(hours=3)
    assert after.created_at == before.created_at
    # One row of tokens per user, replaced by the newer ones.
    (credential,) = await all_credentials(session_factory)
    assert (
        cipher().decrypt(
            credential.access_token_encrypted,
            user_id=after.id,
            purpose=TokenPurpose.ACCESS,
        )
        == "dummy-test-only-second-access"
    )
    assert credential.access_token_expires_at == clock.now + timedelta(hours=8)
    # A second browser: both sessions are valid.
    assert len(await active_sessions(session_factory)) == 2


async def test_two_accounts_are_two_users(
    session_factory: SessionFactory, sign_in: LoginRecorder
) -> None:
    await sign_in(github_user(), user_tokens(), None)
    await sign_in(
        github_user(OTHER_GITHUB_USER_ID, OTHER_LOGIN_NAME), user_tokens(), None
    )

    first, second = await all_users(session_factory)
    assert first.id != second.id
    credentials = await all_credentials(session_factory)
    assert [row.user_id for row in credentials] == [first.id, second.id]
    # Equal tokens, different users: not recognisable as equal, and not
    # readable in each other's place.
    assert (
        credentials[0].access_token_encrypted != credentials[1].access_token_encrypted
    )
    assert not cipher().is_current(
        credentials[0].access_token_encrypted,
        user_id=second.id,
        purpose=TokenPurpose.ACCESS,
    )


async def test_every_sign_in_gets_a_new_session_token(
    session_factory: SessionFactory, sign_in: LoginRecorder
) -> None:
    tokens = {
        (await sign_in(github_user(), user_tokens(), None)).token for _ in range(5)
    }

    assert len(tokens) == 5
    hashes = {row.token_sha256 for row in await all_sessions(session_factory)}
    assert hashes == {session_token_hash(token) for token in tokens}


# --- The session the browser had before -----------------------------------------------


async def test_browsers_previous_session_ends_with_the_new_sign_in(
    session_factory: SessionFactory, sign_in: LoginRecorder, clock: MovingClock
) -> None:
    first = await sign_in(github_user(), user_tokens(), None)
    clock.advance(minutes=10)

    second = await sign_in(github_user(), user_tokens(), first.token)

    old, new = await all_sessions(session_factory)
    assert old.revoked_at == clock.now
    assert new.revoked_at is None
    assert new.token_sha256 == session_token_hash(second.token)
    # The value the browser brought along is never reused as the new token.
    assert second.token != first.token


async def test_switching_accounts_ends_the_first_accounts_session(
    session_factory: SessionFactory, sign_in: LoginRecorder
) -> None:
    first = await sign_in(github_user(), user_tokens(), None)

    await sign_in(
        github_user(OTHER_GITHUB_USER_ID, OTHER_LOGIN_NAME), user_tokens(), first.token
    )

    old, new = await all_sessions(session_factory)
    assert old.revoked_at is not None
    assert new.revoked_at is None
    assert old.user_id != new.user_id


@pytest.mark.parametrize(
    "previous",
    ["", "garbage", "x" * 43, "x" * 5000, "'; DROP TABLE sessions; --", "é" * 43],
)
async def test_made_up_previous_session_changes_nothing(
    session_factory: SessionFactory, sign_in: LoginRecorder, previous: str
) -> None:
    kept = await sign_in(github_user(), user_tokens(), None)

    await sign_in(github_user(), user_tokens(), previous)

    # A browser cannot make CodeSage adopt a value it brings along (session
    # fixation), and cannot end a session whose token it does not have.
    sessions = await all_sessions(session_factory)
    assert [row.revoked_at for row in sessions] == [None, None]
    assert sessions[0].token_sha256 == session_token_hash(kept.token)
    if is_well_formed(previous):
        assert session_token_hash(previous) not in {s.token_sha256 for s in sessions}


# --- All or nothing -------------------------------------------------------------------


@pytest.mark.parametrize(
    "broken_step",
    ["save_credential", "create_session", "revoke_sessions_over_limit"],
)
async def test_failure_at_any_step_leaves_nothing_behind(
    session_factory: SessionFactory,
    sign_in: LoginRecorder,
    monkeypatch: pytest.MonkeyPatch,
    broken_step: str,
) -> None:
    async def fail(*args: object, **kwargs: object) -> None:
        raise ConnectionError("lost the database half-way")

    module = (
        "app.repositories.user_credentials"
        if broken_step == "save_credential"
        else "app.repositories.sessions"
    )
    monkeypatch.setattr(f"{module}.{broken_step}", fail)

    with pytest.raises(ConnectionError):
        await sign_in(github_user(), user_tokens(), None)

    # No user without tokens, no tokens without a session: one transaction.
    assert await all_users(session_factory) == []
    assert await all_credentials(session_factory) == []
    assert await all_sessions(session_factory) == []


async def test_failed_sign_in_does_not_end_the_previous_session(
    session_factory: SessionFactory,
    sign_in: LoginRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = await sign_in(github_user(), user_tokens(), None)

    async def fail(*args: object, **kwargs: object) -> None:
        raise ConnectionError("lost the database half-way")

    monkeypatch.setattr("app.repositories.sessions.create_session", fail)
    with pytest.raises(ConnectionError):
        await sign_in(
            github_user(login="renamed-octo"),
            user_tokens(access="dummy-test-only-second-access"),
            first.token,
        )

    # Rolled back as a whole: still signed in, old label, old tokens.
    (session,) = await all_sessions(session_factory)
    assert session.revoked_at is None
    assert (await all_users(session_factory))[0].github_login == LOGIN_NAME
    (credential,) = await all_credentials(session_factory)
    assert (
        cipher().decrypt(
            credential.access_token_encrypted,
            user_id=credential.user_id,
            purpose=TokenPurpose.ACCESS,
        )
        == DUMMY_ACCESS
    )


def test_recorder_runs_one_transaction() -> None:
    # Parsed and printed again: comments are gone, only code is counted.
    source = ast.unparse(ast.parse(textwrap.dedent(inspect.getsource(LoginRecorder))))

    # One `begin()` around all five steps, and the log line after it.
    assert source.count("session.begin()") == 1
    assert source.count("async with") == 1
    steps = [
        "upsert_github_user(",
        "save_credential(",
        "revoke_session(",
        "create_session(",
        "revoke_sessions_over_limit(",
        "log.info(",
    ]
    positions = [source.index(step) for step in steps]
    assert positions == sorted(positions)


# --- The limit on sessions per user ---------------------------------------------------


async def test_oldest_sessions_end_when_the_limit_is_passed(
    session_factory: SessionFactory, clock: MovingClock
) -> None:
    sign_in = recorder(session_factory, clock, max_sessions=3)
    granted = []
    for _ in range(5):
        granted.append(await sign_in(github_user(), user_tokens(), None))
        clock.advance(minutes=1)

    rows = await all_sessions(session_factory)
    # The two oldest are over, the three newest are valid.
    assert [row.revoked_at is None for row in rows] == [False, False, True, True, True]
    assert {row.token_sha256 for row in rows if row.revoked_at is None} == {
        session_token_hash(grant.token) for grant in granted[2:]
    }


async def test_limit_counts_per_user(
    session_factory: SessionFactory, clock: MovingClock
) -> None:
    sign_in = recorder(session_factory, clock, max_sessions=2)
    for _ in range(3):
        await sign_in(github_user(), user_tokens(), None)
        await sign_in(
            github_user(OTHER_GITHUB_USER_ID, OTHER_LOGIN_NAME), user_tokens(), None
        )
        clock.advance(minutes=1)

    first, second = await all_users(session_factory)
    active = await active_sessions(session_factory)
    assert [row.user_id for row in active].count(first.id) == 2
    assert [row.user_id for row in active].count(second.id) == 2


async def test_expired_sessions_do_not_count_against_the_limit(
    session_factory: SessionFactory, clock: MovingClock
) -> None:
    sign_in = recorder(session_factory, clock, max_sessions=2)
    await sign_in(github_user(), user_tokens(), None)
    await sign_in(github_user(), user_tokens(), None)
    clock.advance(days=8)

    await sign_in(github_user(), user_tokens(), None)

    # The two old ones ended by themselves; nothing had to be revoked.
    assert [row.revoked_at for row in await all_sessions(session_factory)] == [None] * 3


def test_default_limit_is_ten() -> None:
    assert MAX_SESSIONS_PER_USER == 10


async def test_limit_holds_when_many_sign_ins_arrive_at_once(
    committing_sessions: SessionFactory,
) -> None:
    # Really committing, each sign-in on its own connection: nothing but
    # the database keeps them apart.
    sign_in = recorder(committing_sessions)

    results = await asyncio.gather(
        *(sign_in(github_user(), user_tokens(), None) for _ in range(16))
    )

    # A new account, sixteen times at the same moment: one user row ...
    (user,) = await all_users(committing_sessions)
    assert len(await all_credentials(committing_sessions)) == 1
    # ... sixteen sessions created, and never more than ten valid.
    assert len({grant.token for grant in results}) == 16
    assert len(await all_sessions(committing_sessions)) == 16
    active = await active_sessions(committing_sessions)
    assert len(active) == MAX_SESSIONS_PER_USER
    assert {row.user_id for row in active} == {user.id}


async def test_limit_holds_for_an_existing_user_too(
    committing_sessions: SessionFactory,
) -> None:
    sign_in = recorder(committing_sessions, max_sessions=3)
    await sign_in(github_user(), user_tokens(), None)

    for _ in range(3):
        await asyncio.gather(
            *(sign_in(github_user(), user_tokens(), None) for _ in range(6))
        )
        assert len(await active_sessions(committing_sessions)) == 3


async def test_sign_ins_of_different_users_do_not_wait_for_each_other(
    committing_sessions: SessionFactory,
) -> None:
    sign_in = recorder(committing_sessions, max_sessions=2)

    await asyncio.gather(
        *(
            sign_in(
                github_user(1000 + number % 4, f"user-{number % 4}"),
                user_tokens(),
                None,
            )
            for number in range(20)
        )
    )

    users = await all_users(committing_sessions)
    assert len(users) == 4
    active = [row.user_id for row in await active_sessions(committing_sessions)]
    assert all(active.count(user.id) == 2 for user in users)


async def test_limit_function_needs_the_lock_its_caller_holds(
    committing_sessions: SessionFactory,
) -> None:
    # The same steps WITHOUT the user's row lock: here the limit is passed.
    # This is what `upsert_github_user` prevents, and why the recorder
    # calls it first.
    sign_in = recorder(committing_sessions)
    await sign_in(github_user(), user_tokens(), None)
    (user,) = await all_users(committing_sessions)
    created = asyncio.Barrier(6)
    counted = asyncio.Barrier(6)

    async def unlocked(number: int) -> None:
        async with committing_sessions() as session, session.begin():
            await session_queries.create_session(
                session,
                SIGN_IN,
                user.id,
                session_token_hash(f"unlocked-{number}".ljust(43, "u")),
                NOW + timedelta(seconds=number + 1),
                NOW + MAX_AGE,
            )
            # 1. All six have inserted, none has committed.
            await created.wait()
            # 2. Each one counts: it sees the committed session and its own,
            #    two in all, which is within a limit of two. Nothing to end.
            ended = await session_queries.revoke_sessions_over_limit(
                session, SIGN_IN, user.id, 2, NOW + timedelta(minutes=1)
            )
            assert ended == 0
            # 3. Only then do they commit. (Held here so that the outcome
            #    does not depend on timing.)
            await counted.wait()

    await asyncio.gather(*(unlocked(number) for number in range(6)))

    # Seven valid sessions against a limit of two.
    assert len(await active_sessions(committing_sessions)) == 7


# --- Constraints of the tables --------------------------------------------------------


_NEW_SESSION = (
    "INSERT INTO sessions "
    "(user_id, token_sha256, created_at, last_seen_at, expires_at) "
)


@pytest.mark.parametrize(
    "statement",
    [
        # A session hash that is not 32 bytes.
        _NEW_SESSION
        + "VALUES (:user, '\\x00', now(), now(), now() + interval '1 day')",
        # A session that ends before it begins.
        _NEW_SESSION
        + "VALUES (:user, sha256('a'), now(), now(), now() - interval '1 day')",
        # A session that was used before it began.
        _NEW_SESSION + "VALUES (:user, sha256('a'), now(), now() - interval '1 hour', "
        "now() + interval '1 day')",
        # A session of nobody.
        _NEW_SESSION + "VALUES (:user + 999999, sha256('b'), now(), now(), "
        "now() + interval '1 day')",
        # The same token hash twice.
        _NEW_SESSION
        + "SELECT :user, token_sha256, now(), now(), now() + interval '1 day' "
        "FROM sessions",
        # A second row of tokens for the same user.
        "INSERT INTO user_credentials (user_id, access_token_encrypted) "
        "VALUES (:user, 'x')",
        # An expiry time for a refresh token that is not there.
        "UPDATE user_credentials SET refresh_token_encrypted = NULL "
        "WHERE user_id = :user",
        # The same GitHub account twice.
        "INSERT INTO users (github_user_id, github_login, last_login_at) "
        "SELECT github_user_id, 'twin', now() FROM users WHERE id = :user",
        # An account number GitHub never issues.
        "INSERT INTO users (github_user_id, github_login, last_login_at) "
        "VALUES (0 * CAST(:user AS bigint), 'nobody', now())",
    ],
)
async def test_database_refuses_impossible_rows(
    session_factory: SessionFactory, sign_in: LoginRecorder, statement: str
) -> None:
    await sign_in(github_user(), user_tokens(), None)
    (user,) = await all_users(session_factory)

    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(text(statement), {"user": user.id})


async def test_deleting_a_user_deletes_tokens_and_sessions(
    session_factory: SessionFactory, sign_in: LoginRecorder
) -> None:
    await sign_in(github_user(), user_tokens(), None)
    await sign_in(
        github_user(OTHER_GITHUB_USER_ID, OTHER_LOGIN_NAME), user_tokens(), None
    )

    async with session_factory() as session, session.begin():
        await session.execute(
            text("DELETE FROM users WHERE github_user_id = :id"),
            {"id": GITHUB_USER_ID},
        )

    # Tokens and sessions never outlive their user; the other user is untouched.
    (remaining,) = await all_users(session_factory)
    assert remaining.github_user_id == OTHER_GITHUB_USER_ID
    assert [row.user_id for row in await all_credentials(session_factory)] == [
        remaining.id
    ]
    assert [row.user_id for row in await all_sessions(session_factory)] == [
        remaining.id
    ]


# --- The log line ---------------------------------------------------------------------


async def test_log_line_has_ids_and_counts_only(
    session_factory: SessionFactory, clock: MovingClock
) -> None:
    sign_in = recorder(session_factory, clock, max_sessions=1)
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    first = await sign_in(github_user(), user_tokens(), None)
    second = await sign_in(github_user(), user_tokens(refresh=None), None)

    one, two = (json.loads(line) for line in buffer.getvalue().splitlines())
    (user,) = await all_users(session_factory)
    assert one["event"] == "user_signed_in"
    assert (one["user_id"], one["github_user_id"]) == (user.id, GITHUB_USER_ID)
    assert (one["new_user"], one["refreshable"], one["ended_over_limit"]) == (
        True,
        True,
        0,
    )
    assert (two["new_user"], two["refreshable"], two["ended_over_limit"]) == (
        False,
        False,
        1,
    )
    logged = buffer.getvalue()
    for value in (
        DUMMY_ACCESS,
        DUMMY_REFRESH,
        first.token,
        second.token,
        LOGIN_NAME,
        "Octo Cat",
        DUMMY_KEY,
    ):
        assert value not in logged
    # Nothing was blanked by the log filter: no field has a telling name.
    assert "[REDACTED]" not in logged


# --- Every query names who is asking --------------------------------------------------


def _public_queries() -> list[tuple[str, Any]]:
    found = []
    for module in (
        user_queries,
        credential_queries,
        session_queries,
        access_queries,
    ):
        for name, function in inspect.getmembers(module, inspect.iscoroutinefunction):
            if not name.startswith("_") and function.__module__ == module.__name__:
                found.append((f"{module.__name__.rsplit('.', 1)[1]}.{name}", function))
    return found


def test_all_queries_of_the_four_modules_are_found() -> None:
    assert {name for name, _ in _public_queries()} == {
        "users.upsert_github_user",
        "users.lock_user",
        "users.lock_user_by_github_id",
        "users.request_access_sync",
        "users.record_access_sync",
        "users.defer_access_sync",
        "users.clear_access_sync",
        "users.list_due_for_access_sync",
        "users.is_due_for_access_sync",
        "users.list_access_overview",
        "user_credentials.save_credential",
        "user_credentials.get_credential",
        "user_credentials.lock_credential",
        "user_credentials.delete_credential",
        "user_credentials.lock_credentials_after",
        "user_credentials.replace_ciphertexts",
        "sessions.create_session",
        "sessions.find_active_session",
        "sessions.touch_session",
        "sessions.revoke_session",
        "sessions.revoke_user_sessions",
        "sessions.revoke_sessions_over_limit",
        "sessions.purge_ended_sessions",
        "repo_access.replace_user_access",
        "repo_access.delete_user_access",
        "repo_access.delete_repository_access",
        "repo_access.delete_installation_access",
        "repo_access.delete_expired_access",
        "repo_access.effective_access",
    }


@pytest.mark.parametrize(
    "query", [function for _, function in _public_queries()], ids=lambda f: f.__name__
)
@pytest.mark.parametrize("ctx", [None, "github_sign_in", object()])
async def test_query_without_a_context_is_refused_before_it_runs(
    query: Any, ctx: object
) -> None:
    # Filler for the remaining arguments; none of them is ever looked at.
    # Some functions take theirs by keyword only.
    remaining = list(inspect.signature(query).parameters.values())[2:]
    by_position = [None for p in remaining if p.kind is p.POSITIONAL_OR_KEYWORD]
    by_keyword = {p.name: None for p in remaining if p.kind is p.KEYWORD_ONLY}
    assert len(by_position) + len(by_keyword) == len(remaining)

    # No session is needed to find out: the check comes first.
    with pytest.raises(TypeError, match="SystemContext"):
        await query(None, ctx, *by_position, **by_keyword)


# --- Nobody new, at the moment -------------------------------------------------------

CLOSE = "UPDATE app_settings SET signups_enabled = false"


async def _sql(factory: SessionFactory, *statements: str) -> None:
    async with factory() as session, session.begin():
        for statement in statements:
            await session.execute(text(statement))


async def _nothing_stored(factory: SessionFactory) -> bool:
    return not (
        await all_users(factory)
        or await all_credentials(factory)
        or await all_sessions(factory)
    )


@pytest.mark.parametrize(
    "why",
    [
        (CLOSE,),
        # Without the row nobody knows, so it is closed.
        (
            "SET LOCAL session_replication_role = replica",
            "DELETE FROM app_settings",
        ),
    ],
    ids=["switched off", "no row"],
)
async def test_nobody_new_is_stored_while_it_is_closed(
    session_factory: SessionFactory, why: tuple[str, ...]
) -> None:
    await _sql(session_factory, *why)
    queued: list[int] = []

    async def queue(user_id: int) -> bool:
        queued.append(user_id)
        return True

    sign_in = LoginRecorder(
        session_factory, cipher(), max_age=MAX_AGE, request_access_sync=queue
    )

    with pytest.raises(SignupsClosedError) as caught:
        await sign_in(github_user(), user_tokens(), None)

    assert str(caught.value) == ""
    assert await _nothing_stored(session_factory)
    assert queued == []


async def test_whoever_was_here_before_still_gets_in(
    session_factory: SessionFactory, sign_in: LoginRecorder
) -> None:
    await sign_in(github_user(), user_tokens(), None)
    await _sql(session_factory, CLOSE)

    await sign_in(github_user(login="renamed"), user_tokens(), None)

    assert [user.github_login for user in await all_users(session_factory)] == [
        "renamed"
    ]
    assert len(await active_sessions(session_factory)) == 2


async def test_an_administrator_gets_in_for_the_first_time(
    session_factory: SessionFactory,
) -> None:
    await _sql(session_factory, CLOSE)
    sign_in = recorder(session_factory, admins=frozenset({GITHUB_USER_ID}))

    await sign_in(github_user(), user_tokens(), None)
    with pytest.raises(SignupsClosedError):
        await sign_in(github_user(OTHER_GITHUB_USER_ID), user_tokens(), None)

    (user,) = await all_users(session_factory)
    assert user.github_user_id == GITHUB_USER_ID


async def test_a_refusal_leaves_the_session_of_this_browser_alone(
    session_factory: SessionFactory, sign_in: LoginRecorder
) -> None:
    mine = await sign_in(github_user(), user_tokens(), None)
    await _sql(session_factory, CLOSE)

    with pytest.raises(SignupsClosedError):
        await sign_in(github_user(OTHER_GITHUB_USER_ID), user_tokens(), mine.token)

    (session,) = await active_sessions(session_factory)
    assert session.token_sha256 == session_token_hash(mine.token)


async def test_a_sign_in_waits_for_somebody_who_is_closing_it(
    committing_sessions: SessionFactory,
) -> None:
    async with committing_sessions() as session, session.begin():
        await session.execute(text(CLOSE))
        new = asyncio.create_task(
            recorder(committing_sessions)(github_user(), user_tokens(), None)
        )
        done, _ = await asyncio.wait({new}, timeout=0.5)
        assert not done

    with pytest.raises(SignupsClosedError):
        await new
    assert await _nothing_stored(committing_sessions)


async def test_closing_it_waits_for_a_sign_in_under_way(
    committing_sessions: SessionFactory,
) -> None:
    """So nobody new appears after an administrator was told that it is closed."""
    async with committing_sessions() as session, session.begin():
        assert await new_users_allowed(session, SIGN_IN) is True
        closing = asyncio.create_task(_sql(committing_sessions, CLOSE))
        done, _ = await asyncio.wait({closing}, timeout=0.5)
        assert not done
    await closing


async def test_two_new_people_at_once_do_not_wait_for_each_other(
    committing_sessions: SessionFactory,
) -> None:
    async with committing_sessions() as session, session.begin():
        assert await new_users_allowed(session, SIGN_IN) is True
        await asyncio.wait_for(
            recorder(committing_sessions)(github_user(), user_tokens(), None), 5
        )
    assert len(await all_users(committing_sessions)) == 1
