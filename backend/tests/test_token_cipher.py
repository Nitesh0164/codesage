"""The cipher for stored user tokens. No database, no network."""

import base64
import json
import traceback

import pytest
from cryptography.fernet import Fernet

from app.auth.token_cipher import (
    TokenCipher,
    TokenPurpose,
    UnreadableTokenError,
    generate_key,
)
from support.keys import DUMMY_KEY, DUMMY_OLD_KEY, DUMMY_OTHER_KEY
from support.oauth import DUMMY_ACCESS, DUMMY_REFRESH

ACCESS = TokenPurpose.ACCESS
REFRESH = TokenPurpose.REFRESH


@pytest.fixture
def cipher() -> TokenCipher:
    return TokenCipher([DUMMY_KEY])


def _raw(key: str, envelope: object) -> str:
    """A value encrypted with the right key but with a made-up content."""
    return Fernet(key).encrypt(json.dumps(envelope).encode()).decode("ascii")


# --- Round trip ----------------------------------------------------------------


def test_what_was_encrypted_can_be_read_back(cipher: TokenCipher) -> None:
    stored = cipher.encrypt(DUMMY_ACCESS, user_id=7, purpose=ACCESS)

    assert cipher.decrypt(stored, user_id=7, purpose=ACCESS) == DUMMY_ACCESS


def test_stored_value_does_not_contain_the_token(cipher: TokenCipher) -> None:
    stored = cipher.encrypt(DUMMY_ACCESS, user_id=7, purpose=ACCESS)

    assert DUMMY_ACCESS not in stored
    # Not in the bytes behind the base64 either.
    assert DUMMY_ACCESS.encode() not in base64.urlsafe_b64decode(stored)
    # Plain text for a text column.
    assert stored.isascii()


def test_same_token_encrypts_differently_every_time(cipher: TokenCipher) -> None:
    values = {
        cipher.encrypt(DUMMY_ACCESS, user_id=7, purpose=ACCESS) for _ in range(20)
    }

    # A random start value per encryption: equal tokens are not recognisable
    # as equal in the database.
    assert len(values) == 20


def test_tokens_with_unusual_characters_survive(cipher: TokenCipher) -> None:
    for token in ('a"b\\c', "ünï-cödé", "x" * 4000, " leading and trailing "):
        stored = cipher.encrypt(token, user_id=1, purpose=REFRESH)

        assert cipher.decrypt(stored, user_id=1, purpose=REFRESH) == token


# --- Bound to user and purpose -----------------------------------------------------


def test_value_cannot_be_read_for_another_user(cipher: TokenCipher) -> None:
    stored = cipher.encrypt(DUMMY_ACCESS, user_id=7, purpose=ACCESS)

    # Copied into another user's row by someone who can write to the
    # database: it does not open there.
    with pytest.raises(UnreadableTokenError):
        cipher.decrypt(stored, user_id=8, purpose=ACCESS)


def test_value_cannot_be_read_for_another_purpose(cipher: TokenCipher) -> None:
    stored = cipher.encrypt(DUMMY_REFRESH, user_id=7, purpose=REFRESH)

    # A refresh token moved into the access-token column would otherwise be
    # sent to GitHub as a Bearer token.
    with pytest.raises(UnreadableTokenError):
        cipher.decrypt(stored, user_id=7, purpose=ACCESS)


@pytest.mark.parametrize(
    "envelope",
    [
        {"u": True, "p": "access", "v": "token"},
        {"u": "1", "p": "access", "v": "token"},
        {"u": 1.0, "p": "access", "v": "token"},
        {"u": 1, "p": "access"},
        {"u": 1, "p": "access", "v": ""},
        {"u": 1, "p": "access", "v": 5},
        {"u": 1, "p": "access", "v": None},
        {"p": "access", "v": "token"},
        {"u": 1, "v": "token"},
        ["u", 1],
        "token",
        None,
    ],
)
def test_right_key_but_wrong_content_is_refused(
    cipher: TokenCipher, envelope: object
) -> None:
    with pytest.raises(UnreadableTokenError):
        cipher.decrypt(_raw(DUMMY_KEY, envelope), user_id=1, purpose=ACCESS)


def test_bare_token_without_the_envelope_is_refused(cipher: TokenCipher) -> None:
    bare = Fernet(DUMMY_KEY).encrypt(DUMMY_ACCESS.encode()).decode("ascii")

    with pytest.raises(UnreadableTokenError):
        cipher.decrypt(bare, user_id=1, purpose=ACCESS)


# --- Damaged values, wrong keys ------------------------------------------------------


def test_another_key_cannot_read_the_value(cipher: TokenCipher) -> None:
    stored = cipher.encrypt(DUMMY_ACCESS, user_id=7, purpose=ACCESS)

    with pytest.raises(UnreadableTokenError):
        TokenCipher([DUMMY_OTHER_KEY]).decrypt(stored, user_id=7, purpose=ACCESS)


def test_changed_value_is_refused_not_decrypted_to_nonsense(
    cipher: TokenCipher,
) -> None:
    stored = cipher.encrypt(DUMMY_ACCESS, user_id=7, purpose=ACCESS)
    raw = bytearray(base64.urlsafe_b64decode(stored))

    # Flip one bit at a time, across the whole value.
    for position in range(0, len(raw), 7):
        changed = bytearray(raw)
        changed[position] ^= 0x01
        tampered = base64.urlsafe_b64encode(bytes(changed)).decode("ascii")

        with pytest.raises(UnreadableTokenError):
            cipher.decrypt(tampered, user_id=7, purpose=ACCESS)


@pytest.mark.parametrize(
    "stored",
    ["", "x", "not base64 !!", "gAAAAA", "ünïcödé", DUMMY_ACCESS, "a" * 500],
)
def test_garbage_is_refused(cipher: TokenCipher, stored: str) -> None:
    with pytest.raises(UnreadableTokenError):
        cipher.decrypt(stored, user_id=7, purpose=ACCESS)

    assert cipher.is_current(stored, user_id=7, purpose=ACCESS) is False


def test_error_carries_nothing_about_the_value(cipher: TokenCipher) -> None:
    stored = cipher.encrypt(DUMMY_ACCESS, user_id=7, purpose=ACCESS)

    with pytest.raises(UnreadableTokenError) as caught:
        cipher.decrypt(stored, user_id=8, purpose=ACCESS)

    error = caught.value
    text = "\n".join([str(error), repr(error), *traceback.format_exception(error)])
    assert DUMMY_ACCESS not in text
    assert stored not in text
    assert DUMMY_KEY not in text
    # No library exception travels along.
    assert error.__cause__ is None
    assert error.__context__ is None


# --- Several keys: rotation -----------------------------------------------------------


def test_first_key_writes_and_every_key_reads() -> None:
    written_with_old = TokenCipher([DUMMY_OLD_KEY]).encrypt(
        DUMMY_ACCESS, user_id=7, purpose=ACCESS
    )
    both = TokenCipher([DUMMY_KEY, DUMMY_OLD_KEY])

    # Old rows stay readable while the new key is already in front ...
    assert both.decrypt(written_with_old, user_id=7, purpose=ACCESS) == DUMMY_ACCESS
    # ... and everything new is written with the first key only.
    written_now = both.encrypt(DUMMY_ACCESS, user_id=7, purpose=ACCESS)
    assert (
        TokenCipher([DUMMY_KEY]).decrypt(written_now, user_id=7, purpose=ACCESS)
        == DUMMY_ACCESS
    )
    with pytest.raises(UnreadableTokenError):
        TokenCipher([DUMMY_OLD_KEY]).decrypt(written_now, user_id=7, purpose=ACCESS)


def test_is_current_tells_which_values_still_depend_on_an_old_key() -> None:
    old = TokenCipher([DUMMY_OLD_KEY]).encrypt(DUMMY_ACCESS, user_id=7, purpose=ACCESS)
    both = TokenCipher([DUMMY_KEY, DUMMY_OLD_KEY])
    new = both.encrypt(DUMMY_ACCESS, user_id=7, purpose=ACCESS)

    assert both.is_current(old, user_id=7, purpose=ACCESS) is False
    assert both.is_current(new, user_id=7, purpose=ACCESS) is True
    # "Current" includes "in the right place".
    assert both.is_current(new, user_id=8, purpose=ACCESS) is False
    assert both.is_current(new, user_id=7, purpose=REFRESH) is False


def test_reencrypting_moves_a_value_to_the_first_key() -> None:
    old = TokenCipher([DUMMY_OLD_KEY]).encrypt(
        DUMMY_REFRESH, user_id=7, purpose=REFRESH
    )
    both = TokenCipher([DUMMY_KEY, DUMMY_OLD_KEY])

    moved = both.reencrypt(old, user_id=7, purpose=REFRESH)

    assert moved != old
    # The old key can now be removed.
    only_new = TokenCipher([DUMMY_KEY])
    assert only_new.decrypt(moved, user_id=7, purpose=REFRESH) == DUMMY_REFRESH
    assert only_new.is_current(moved, user_id=7, purpose=REFRESH) is True


def test_reencrypting_keeps_the_binding_and_refuses_what_it_cannot_read() -> None:
    both = TokenCipher([DUMMY_KEY, DUMMY_OLD_KEY])
    old = TokenCipher([DUMMY_OLD_KEY]).encrypt(DUMMY_ACCESS, user_id=7, purpose=ACCESS)
    foreign = TokenCipher([DUMMY_OTHER_KEY]).encrypt(
        DUMMY_ACCESS, user_id=7, purpose=ACCESS
    )

    # A rotation cannot be used to "launder" a value into another row.
    with pytest.raises(UnreadableTokenError):
        both.reencrypt(old, user_id=8, purpose=ACCESS)
    with pytest.raises(UnreadableTokenError):
        both.reencrypt(foreign, user_id=7, purpose=ACCESS)


def test_removed_key_makes_its_values_unreadable() -> None:
    old = TokenCipher([DUMMY_OLD_KEY]).encrypt(DUMMY_ACCESS, user_id=7, purpose=ACCESS)

    # The key was dropped without rotating first: the value is lost, and
    # that is reported as "unreadable", not as a crash.
    with pytest.raises(UnreadableTokenError):
        TokenCipher([DUMMY_KEY]).decrypt(old, user_id=7, purpose=ACCESS)


# --- Keys -----------------------------------------------------------------------------


def test_cipher_needs_at_least_one_key() -> None:
    with pytest.raises(ValueError, match="at least one encryption key"):
        TokenCipher([])


def test_invalid_key_is_refused_without_echoing_it() -> None:
    with pytest.raises(ValueError) as caught:  # noqa: PT011
        TokenCipher(["definitely-not-a-fernet-key"])

    assert "definitely-not-a-fernet-key" not in str(caught.value)


def test_cipher_does_not_show_its_keys_when_printed(cipher: TokenCipher) -> None:
    for text in (repr(cipher), str(cipher), f"{cipher}"):
        assert text == "TokenCipher([hidden])"
    assert DUMMY_KEY not in repr(vars(cipher))


def test_generated_keys_are_valid_and_different() -> None:
    keys = {generate_key() for _ in range(20)}

    assert len(keys) == 20
    for key in keys:
        assert len(key) == 44
        assert len(base64.urlsafe_b64decode(key)) == 32
        # Usable as it is.
        fresh = TokenCipher([key])
        stored = fresh.encrypt("token", user_id=1, purpose=ACCESS)
        assert fresh.decrypt(stored, user_id=1, purpose=ACCESS) == "token"


def test_dummy_keys_differ_in_the_signing_half_and_the_encryption_half() -> None:
    raw = [
        base64.urlsafe_b64decode(key)
        for key in (DUMMY_KEY, DUMMY_OLD_KEY, DUMMY_OTHER_KEY)
    ]

    # Otherwise "another key cannot read this" would rest on padding luck.
    assert len({key[:16] for key in raw}) == 3
    assert len({key[16:] for key in raw}) == 3


def test_wrong_key_is_refused_every_single_time() -> None:
    other = TokenCipher([DUMMY_OTHER_KEY])
    both = TokenCipher([DUMMY_KEY, DUMMY_OLD_KEY])
    old = TokenCipher([DUMMY_OLD_KEY])

    # Many values, because each has a fresh random start value.
    for _ in range(600):
        stored = old.encrypt(DUMMY_ACCESS, user_id=7, purpose=ACCESS)

        # The integrity check (HMAC) stops a wrong key before anything is
        # decrypted, so this never depends on what the garbage looks like.
        assert other.is_current(stored, user_id=7, purpose=ACCESS) is False
        assert both.is_current(stored, user_id=7, purpose=ACCESS) is False
        # And a first key that does not fit never hides a later one that does.
        assert both.decrypt(stored, user_id=7, purpose=ACCESS) == DUMMY_ACCESS
