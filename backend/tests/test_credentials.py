"""Stored user tokens: reading them back, and rotating the encryption key.

Against the real test PostgreSQL.
"""

import io
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy import text

from app.auth.token_cipher import TokenPurpose, UnreadableTokenError
from app.cli import new_key, rotate_keys
from app.core.config import Settings
from app.core.logging import configure_logging
from app.services import credentials as credentials_module
from app.services.credentials import (
    RotationReport,
    UserCredentialService,
    decrypt_tokens,
    encrypt_tokens,
)
from support.accounts import (
    MovingClock,
    SessionFactory,
    all_credentials,
    all_users,
    cipher,
    database_dump,
    github_user,
    recorder,
    user_tokens,
)
from support.connection_guard import expecting_refusals
from support.database import TEST_DB_SETTINGS
from support.keys import DUMMY_KEY, DUMMY_OLD_KEY, DUMMY_OTHER_KEY
from support.oauth import DUMMY_ACCESS, DUMMY_REFRESH, LOGIN_NAME, NOW

SettingsFactory = Callable[..., Settings]


def _service(factory: SessionFactory, *keys: str) -> UserCredentialService:
    return UserCredentialService(factory, cipher(*keys))


async def _sign_in_users(
    factory: SessionFactory, count: int, *, key: str = DUMMY_OLD_KEY
) -> list[int]:
    """``count`` users whose tokens were stored with ``key``."""
    sign_in = recorder(factory, MovingClock(), keys=(key,))
    for number in range(count):
        await sign_in(
            github_user(5000 + number, f"user-{number}"),
            user_tokens(
                access=f"dummy-test-only-access-of-{number}",
                refresh=None
                if number % 3 == 2
                else f"dummy-test-only-refresh-of-{number}",
            ),
            None,
        )
    return [user.id for user in await all_users(factory)]


# --- Encrypting and reading back ----------------------------------------------------


def test_encrypted_row_holds_ciphertext_and_plain_expiry_times() -> None:
    stored = encrypt_tokens(cipher(), 7, user_tokens())

    assert stored.user_id == 7
    assert DUMMY_ACCESS not in stored.access_token_encrypted
    assert stored.refresh_token_encrypted is not None
    assert DUMMY_REFRESH not in stored.refresh_token_encrypted
    # Not secret, and useful in queries ("which tokens expire soon").
    assert stored.access_token_expires_at == user_tokens().expires_at
    assert stored.refresh_token_expires_at == user_tokens().refresh_token_expires_at
    # Printing the row shows no ciphertext either.
    assert stored.access_token_encrypted not in repr(stored)
    assert stored.refresh_token_encrypted not in repr(stored)


def test_round_trip_gives_the_same_tokens_back() -> None:
    original = user_tokens()

    restored = decrypt_tokens(cipher(), encrypt_tokens(cipher(), 7, original))

    assert restored.access_token.get_secret_value() == DUMMY_ACCESS
    assert restored.refresh_token is not None
    assert restored.refresh_token.get_secret_value() == DUMMY_REFRESH
    assert restored.expires_at == original.expires_at
    assert restored.refresh_token_expires_at == original.refresh_token_expires_at
    # Still wrapped: printing them shows nothing.
    assert DUMMY_ACCESS not in repr(restored)


def test_row_without_refresh_token_never_gets_an_expiry_time() -> None:
    tokens = user_tokens(refresh=None).model_copy(
        update={"refresh_token_expires_at": NOW}
    )

    stored = encrypt_tokens(cipher(), 7, tokens)

    # The database refuses an expiry time without a token.
    assert stored.refresh_token_encrypted is None
    assert stored.refresh_token_expires_at is None


def test_access_and_refresh_values_cannot_be_swapped() -> None:
    stored = encrypt_tokens(cipher(), 7, user_tokens())
    assert stored.refresh_token_encrypted is not None
    swapped = type(stored)(
        user_id=7,
        access_token_encrypted=stored.refresh_token_encrypted,
        access_token_expires_at=stored.access_token_expires_at,
        refresh_token_encrypted=stored.access_token_encrypted,
        refresh_token_expires_at=stored.refresh_token_expires_at,
    )

    with pytest.raises(UnreadableTokenError):
        decrypt_tokens(cipher(), swapped)


async def test_load_returns_what_the_sign_in_stored(
    session_factory: SessionFactory,
) -> None:
    (user_id,) = await _sign_in_users(session_factory, 1, key=DUMMY_KEY)

    tokens = await _service(session_factory, DUMMY_KEY).load(user_id)

    assert tokens is not None
    assert tokens.access_token.get_secret_value() == "dummy-test-only-access-of-0"
    assert tokens.refresh_token is not None
    assert tokens.refresh_token.get_secret_value() == "dummy-test-only-refresh-of-0"
    assert tokens.expires_at == user_tokens().expires_at


async def test_load_for_a_user_without_tokens_is_none(
    session_factory: SessionFactory,
) -> None:
    assert await _service(session_factory, DUMMY_KEY).load(123456) is None


async def test_tokens_stored_with_a_lost_key_are_treated_as_absent(
    session_factory: SessionFactory,
) -> None:
    (user_id,) = await _sign_in_users(session_factory, 1, key=DUMMY_OLD_KEY)
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    # No crash: the user has to sign in again.
    assert await _service(session_factory, DUMMY_KEY).load(user_id) is None

    (event,) = (json.loads(line) for line in buffer.getvalue().splitlines())
    assert (event["event"], event["user_id"]) == ("user_tokens_unreadable", user_id)
    assert event["level"] == "error"
    assert "dummy-test-only" not in buffer.getvalue()


async def test_token_copied_into_another_users_row_is_not_used(
    session_factory: SessionFactory,
) -> None:
    victim, attacker = await _sign_in_users(session_factory, 2, key=DUMMY_KEY)
    # Somebody with write access to the database, but without the key,
    # copies the victim's stored tokens into their own row.
    async with session_factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE user_credentials AS mine SET "
                "access_token_encrypted = theirs.access_token_encrypted, "
                "refresh_token_encrypted = theirs.refresh_token_encrypted "
                "FROM user_credentials AS theirs "
                "WHERE mine.user_id = :attacker AND theirs.user_id = :victim"
            ),
            {"attacker": attacker, "victim": victim},
        )

    service = _service(session_factory, DUMMY_KEY)

    # CodeSage would otherwise act for the attacker with the victim's token.
    assert await service.load(attacker) is None
    assert await service.load(victim) is not None


# --- Rotating the key ---------------------------------------------------------------


async def test_rotation_moves_every_row_to_the_first_key(
    session_factory: SessionFactory,
) -> None:
    user_ids = await _sign_in_users(session_factory, 5, key=DUMMY_OLD_KEY)
    before = {row.user_id: row for row in await all_credentials(session_factory)}

    report = await _service(session_factory, DUMMY_KEY, DUMMY_OLD_KEY).rotate()

    assert report == RotationReport(
        checked=5, reencrypted=5, already_current=0, unreadable=0
    )
    # The old key can be removed now: the new one alone reads every row,
    # and every token is the one that was stored.
    only_new = _service(session_factory, DUMMY_KEY)
    for number, user_id in enumerate(user_ids):
        tokens = await only_new.load(user_id)
        assert tokens is not None
        assert (
            tokens.access_token.get_secret_value()
            == f"dummy-test-only-access-of-{number}"
        )
        assert (tokens.refresh_token is None) == (number % 3 == 2)
    after = {row.user_id: row for row in await all_credentials(session_factory)}
    for user_id in user_ids:
        assert (
            after[user_id].access_token_encrypted
            != before[user_id].access_token_encrypted
        )
        # Only the ciphertext changed.
        assert (
            after[user_id].access_token_expires_at
            == before[user_id].access_token_expires_at
        )
        assert (
            after[user_id].refresh_token_expires_at
            == before[user_id].refresh_token_expires_at
        )
    # ... and the old key alone reads none of them any more.
    old_only = _service(session_factory, DUMMY_OLD_KEY)
    assert [await old_only.load(user_id) for user_id in user_ids] == [None] * 5


async def test_rotation_can_be_run_again_and_changes_nothing_then(
    session_factory: SessionFactory,
) -> None:
    await _sign_in_users(session_factory, 3, key=DUMMY_OLD_KEY)
    service = _service(session_factory, DUMMY_KEY, DUMMY_OLD_KEY)
    await service.rotate()
    first = [
        row.access_token_encrypted for row in await all_credentials(session_factory)
    ]

    report = await service.rotate()

    assert report == RotationReport(
        checked=3, reencrypted=0, already_current=3, unreadable=0
    )
    second = [
        row.access_token_encrypted for row in await all_credentials(session_factory)
    ]
    assert second == first


async def test_rotation_walks_the_whole_table_in_pages(
    session_factory: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(credentials_module, "ROTATION_PAGE", 2)
    user_ids = await _sign_in_users(session_factory, 7, key=DUMMY_OLD_KEY)

    report = await _service(session_factory, DUMMY_KEY, DUMMY_OLD_KEY).rotate()

    # Four pages (2 + 2 + 2 + 1), nobody skipped, nobody done twice.
    assert (report.checked, report.reencrypted) == (7, 7)
    only_new = _service(session_factory, DUMMY_KEY)
    assert all([await only_new.load(user_id) for user_id in user_ids])


async def test_rotation_handles_a_mix_of_old_new_and_unreadable_rows(
    session_factory: SessionFactory,
) -> None:
    await _sign_in_users(session_factory, 3, key=DUMMY_OLD_KEY)
    current = recorder(session_factory, keys=(DUMMY_KEY,))
    await current(github_user(6000, "already-current"), user_tokens(), None)
    lost = recorder(session_factory, keys=(DUMMY_OTHER_KEY,))
    await lost(github_user(6001, "key-was-lost"), user_tokens(), None)
    before = {row.user_id: row for row in await all_credentials(session_factory)}

    report = await _service(session_factory, DUMMY_KEY, DUMMY_OLD_KEY).rotate()

    assert report == RotationReport(
        checked=5, reencrypted=3, already_current=1, unreadable=1
    )
    after = {row.user_id: row for row in await all_credentials(session_factory)}
    users = {user.github_login: user.id for user in await all_users(session_factory)}
    # Nothing is deleted or overwritten by a rotation: the row that no key
    # opens and the row that was already current are exactly as before.
    for login in ("key-was-lost", "already-current"):
        assert (
            after[users[login]].access_token_encrypted
            == before[users[login]].access_token_encrypted
        )


async def test_rotation_with_one_key_is_a_check_that_changes_nothing(
    session_factory: SessionFactory,
) -> None:
    await _sign_in_users(session_factory, 2, key=DUMMY_KEY)

    report = await _service(session_factory, DUMMY_KEY).rotate()

    assert report == RotationReport(
        checked=2, reencrypted=0, already_current=2, unreadable=0
    )


async def test_rotation_of_an_empty_table(session_factory: SessionFactory) -> None:
    report = await _service(session_factory, DUMMY_KEY, DUMMY_OLD_KEY).rotate()

    assert report == RotationReport(
        checked=0, reencrypted=0, already_current=0, unreadable=0
    )


async def test_rotation_leaves_no_token_in_database_or_log(
    session_factory: SessionFactory,
) -> None:
    await _sign_in_users(session_factory, 3, key=DUMMY_OLD_KEY)
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    await _service(session_factory, DUMMY_KEY, DUMMY_OLD_KEY).rotate()

    assert "dummy-test-only" not in await database_dump(session_factory)
    (event,) = (json.loads(line) for line in buffer.getvalue().splitlines())
    assert event["event"] == "encryption_keys_rotated"
    assert (event["checked"], event["reencrypted"]) == (3, 3)
    logged = buffer.getvalue()
    for value in ("dummy-test-only", DUMMY_KEY, DUMMY_OLD_KEY, "user-0"):
        assert value not in logged


async def test_sign_in_during_a_rotation_is_not_overwritten(
    committing_sessions: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    (user_id,) = await _sign_in_users(committing_sessions, 1, key=DUMMY_OLD_KEY)
    both = (DUMMY_KEY, DUMMY_OLD_KEY)
    service = _service(committing_sessions, *both)
    sign_in = recorder(committing_sessions, keys=both)
    original = UserCredentialService._rotate_one
    fresh_sign_in: list[object] = []

    async def rotate_slowly(self: UserCredentialService, *args: object) -> str:
        # While the rotation holds this row, the same user signs in again
        # and wants to store newer tokens.
        import asyncio  # noqa: PLC0415

        task = asyncio.create_task(
            sign_in(
                github_user(5000, "user-0"),
                user_tokens(access="dummy-test-only-newer-access"),
                None,
            )
        )
        fresh_sign_in.append(task)
        await asyncio.sleep(0.3)
        # It waits for the row lock: nothing was stored in between.
        assert not task.done()
        return await original(self, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(UserCredentialService, "_rotate_one", rotate_slowly)

    await service.rotate()
    await fresh_sign_in[0]  # type: ignore[misc]

    # The newer tokens win; the rotation did not write the old ones back
    # over them.
    tokens = await _service(committing_sessions, DUMMY_KEY).load(user_id)
    assert tokens is not None
    assert tokens.access_token.get_secret_value() == "dummy-test-only-newer-access"


# --- The two commands ---------------------------------------------------------------


async def test_rotate_command_prints_counts_and_no_secret(
    make_settings: SettingsFactory,
    committing_sessions: SessionFactory,
) -> None:
    await _sign_in_users(committing_sessions, 4, key=DUMMY_OLD_KEY)
    settings = make_settings(
        **TEST_DB_SETTINGS, token_encryption_keys=f"{DUMMY_KEY}, {DUMMY_OLD_KEY}"
    )
    lines: list[str] = []

    code = await rotate_keys.run(settings, lines.append)

    printed = "\n".join(lines)
    assert code == 0
    assert "Keys configured: 2" in printed
    assert "Rows checked:               4" in printed
    assert "re-encrypted now:         4" in printed
    assert "every key but the first can be removed" in printed
    for value in (DUMMY_KEY, DUMMY_OLD_KEY, "dummy-test-only", LOGIN_NAME, "user-0"):
        assert value not in printed
    # And it is true: the first key alone now reads every row.
    only_new = _service(committing_sessions, DUMMY_KEY)
    for user in await all_users(committing_sessions):
        assert await only_new.load(user.id) is not None


async def test_rotate_command_reports_unreadable_rows(
    make_settings: SettingsFactory, committing_sessions: SessionFactory
) -> None:
    await _sign_in_users(committing_sessions, 2, key=DUMMY_OTHER_KEY)
    settings = make_settings(**TEST_DB_SETTINGS, token_encryption_keys=DUMMY_KEY)
    lines: list[str] = []

    assert await rotate_keys.run(settings, lines.append) == 0

    printed = "\n".join(lines)
    assert "unreadable:               2" in printed
    assert "have to sign in again" in printed
    # One key only: nothing to remove.
    assert "can be removed" not in printed


async def test_rotate_command_without_a_key_does_nothing(
    make_settings: SettingsFactory,
) -> None:
    lines: list[str] = []

    assert await rotate_keys.run(make_settings(), lines.append) == 2

    assert "TOKEN_ENCRYPTION_KEYS is not set" in lines[0]


async def test_rotate_command_says_what_it_needs_when_the_database_is_down(
    make_settings: SettingsFactory,
) -> None:
    # A port nothing listens on. The connection guard refuses it before it is
    # dialled, with the error a dead service causes.
    settings = make_settings(
        postgres_host="127.0.0.1", postgres_port=1, token_encryption_keys=DUMMY_KEY
    )
    lines: list[str] = []

    with expecting_refusals(as_outage=True) as refusals:
        assert await rotate_keys.run(settings, lines.append) == 3

    # Only the dead service was asked for, and nothing else.
    assert {(r.kind, r.part, r.found) for r in refusals} == {
        ("PostgreSQL", "port", "1")
    }

    printed = "\n".join(lines)
    assert "could not run" in printed
    assert "uv run poe db-upgrade" in printed
    assert DUMMY_KEY not in printed
    assert "password" not in printed.lower()


def test_new_key_command_prints_one_usable_key(
    capsys: pytest.CaptureFixture[str],
) -> None:
    new_key.main()
    first = capsys.readouterr().out
    new_key.main()
    second = capsys.readouterr().out

    (key_line,) = [line for line in first.splitlines() if len(line.strip()) == 44]
    key = key_line.strip()
    # Accepted by the cipher as it is, and different every time.
    stored = cipher(key).encrypt("token", user_id=1, purpose=TokenPurpose.ACCESS)
    assert (
        cipher(key).decrypt(stored, user_id=1, purpose=TokenPurpose.ACCESS) == "token"
    )
    assert key not in second
    assert "TOKEN_ENCRYPTION_KEYS=<the key>" in first
    assert "rotate-encryption-keys" in first


def test_new_key_command_reads_no_settings_and_writes_nothing() -> None:
    source = Path(new_key.__file__).read_text(encoding="utf-8")

    for forbidden in (
        "get_settings",
        "Settings",
        "open(",
        "write_text",
        "create_engine",
    ):
        assert forbidden not in source


async def test_rotate_command_reports_a_network_problem_by_type_only(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreachable(self: UserCredentialService) -> RotationReport:
        raise ConnectionRefusedError("db.internal.example:5432 refused")

    monkeypatch.setattr(UserCredentialService, "rotate", unreachable)
    lines: list[str] = []

    code = await rotate_keys.run(
        make_settings(token_encryption_keys=DUMMY_KEY), lines.append
    )

    assert code == 3
    printed = "\n".join(lines)
    assert "ConnectionRefusedError" in printed
    assert "db.internal.example" not in printed


def test_rotate_command_refuses_invalid_configuration_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("POSTGRES_PASSWORD", "p" * 40)
    monkeypatch.setenv("REDIS_PASSWORD", "r" * 40)
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEYS", "almost-a-key-but-not-quite")

    with pytest.raises(SystemExit) as caught:
        rotate_keys.main()

    printed = capsys.readouterr().out
    assert caught.value.code == 1
    assert "Invalid configuration:" in printed
    assert "token_encryption_keys" in printed
    assert "almost-a-key-but-not-quite" not in printed


def test_rotate_command_exits_with_the_result_of_the_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("POSTGRES_PASSWORD", "p" * 40)
    monkeypatch.setenv("REDIS_PASSWORD", "r" * 40)

    with pytest.raises(SystemExit) as caught:
        rotate_keys.main()

    # No key configured: nothing to do, said in one line, exit code 2.
    assert caught.value.code == 2
    assert "TOKEN_ENCRYPTION_KEYS is not set" in capsys.readouterr().out
