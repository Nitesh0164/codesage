"""The settings of Phase 2.2: the encryption keys and the session lifetimes."""

import base64
from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.auth.token_cipher import TokenCipher, TokenPurpose, generate_key
from app.core.config import MAX_ENCRYPTION_KEYS, MAX_SESSION_AGE_HOURS, Settings
from support.keys import DUMMY_KEY, DUMMY_OLD_KEY, DUMMY_OTHER_KEY
from support.oauth import CLIENT_ID, DUMMY_CLIENT_SECRET

SettingsFactory = Callable[..., Settings]

REPO_ROOT = Path(__file__).resolve().parents[2]


def _message(caught: pytest.ExceptionInfo[ValidationError]) -> str:
    return str(caught.value)


# --- The encryption keys ------------------------------------------------------------


def test_no_key_by_default_and_blank_means_not_set(
    make_settings: SettingsFactory,
) -> None:
    assert make_settings().token_encryption_keys is None
    assert make_settings().encryption_keys() == ()
    # An empty line in .env is "not set", not "a key of length zero".
    assert make_settings(token_encryption_keys="").encryption_keys() == ()
    assert make_settings(token_encryption_keys="   ").encryption_keys() == ()


def test_one_key(make_settings: SettingsFactory) -> None:
    settings = make_settings(token_encryption_keys=DUMMY_KEY)

    assert settings.encryption_keys() == (DUMMY_KEY,)


def test_several_keys_keep_their_order(make_settings: SettingsFactory) -> None:
    settings = make_settings(
        token_encryption_keys=f" {DUMMY_KEY} ,{DUMMY_OLD_KEY},  {DUMMY_OTHER_KEY}"
    )

    # The first one encrypts. Spaces around the commas are forgiven.
    assert settings.encryption_keys() == (DUMMY_KEY, DUMMY_OLD_KEY, DUMMY_OTHER_KEY)
    # And the cipher accepts exactly what the settings hand over.
    cipher = TokenCipher(settings.encryption_keys())
    stored = cipher.encrypt("token", user_id=1, purpose=TokenPurpose.ACCESS)
    assert TokenCipher([DUMMY_KEY]).is_current(
        stored, user_id=1, purpose=TokenPurpose.ACCESS
    )


def test_keys_never_show_when_settings_are_printed(
    make_settings: SettingsFactory,
) -> None:
    settings = make_settings(token_encryption_keys=f"{DUMMY_KEY},{DUMMY_OLD_KEY}")

    for text in (repr(settings), str(settings), settings.model_dump_json()):
        assert DUMMY_KEY not in text
        assert DUMMY_OLD_KEY not in text
    assert "encryption_keys" not in Settings.model_computed_fields


def _key_of(length: int) -> str:
    return base64.urlsafe_b64encode(b"k" * length).decode("ascii")


@pytest.mark.parametrize(
    ("value", "rule"),
    [
        ("not-a-key", "32 bytes in URL-safe base64"),
        ("x" * 44, "32 bytes in URL-safe base64"),
        # Valid base64, wrong length: 16 and 31 and 33 and 64 bytes.
        (_key_of(16), "32 bytes in URL-safe base64"),
        (_key_of(31), "32 bytes in URL-safe base64"),
        (_key_of(33), "32 bytes in URL-safe base64"),
        (_key_of(64), "32 bytes in URL-safe base64"),
        # The right bytes in the wrong alphabet (standard base64: + and /).
        (base64.b64encode(b"\xfb\xff" * 16).decode("ascii"), "32 bytes in URL-safe"),
        # Padding left out, something appended, a line break inside.
        (DUMMY_KEY.rstrip("="), "32 bytes in URL-safe base64"),
        (DUMMY_KEY + "A", "32 bytes in URL-safe base64"),
        (DUMMY_KEY[:20] + "\n" + DUMMY_KEY[20:], "32 bytes in URL-safe base64"),
        (f'"{DUMMY_KEY}"', "32 bytes in URL-safe base64"),
        ("ünïcödé-key", "32 bytes in URL-safe base64"),
        # One good key does not excuse a bad one next to it.
        (f"{DUMMY_KEY},not-a-key", "32 bytes in URL-safe base64"),
        (f"{DUMMY_KEY},", "empty entry"),
        (f",{DUMMY_KEY}", "empty entry"),
        (f"{DUMMY_KEY},,{DUMMY_OLD_KEY}", "empty entry"),
        (",", "empty entry"),
        (f"{DUMMY_KEY},{DUMMY_KEY}", "same key twice"),
        (f"{DUMMY_KEY}, {DUMMY_OLD_KEY} ,{DUMMY_KEY}", "same key twice"),
    ],
)
def test_malformed_keys_are_refused_at_startup(
    make_settings: SettingsFactory, value: str, rule: str
) -> None:
    with pytest.raises(ValidationError) as caught:
        make_settings(token_encryption_keys=value)

    message = _message(caught)
    assert rule in message
    # The message names the rule and never shows the value, a part of it,
    # or a good key that stood next to the bad one.
    assert DUMMY_KEY not in message
    assert DUMMY_KEY[:12] not in message
    for part in value.split(","):
        if len(part.strip()) >= 8:
            assert part.strip() not in message


def test_error_message_says_how_to_create_a_key(make_settings: SettingsFactory) -> None:
    with pytest.raises(ValidationError) as caught:
        make_settings(token_encryption_keys="not-a-key")

    assert "uv run poe new-encryption-key" in _message(caught)


def test_number_of_keys_is_limited(make_settings: SettingsFactory) -> None:
    keys = [generate_key() for _ in range(MAX_ENCRYPTION_KEYS + 1)]

    assert (
        len(make_settings(token_encryption_keys=",".join(keys[:-1])).encryption_keys())
        == MAX_ENCRYPTION_KEYS
    )
    with pytest.raises(ValidationError) as caught:
        make_settings(token_encryption_keys=",".join(keys))
    assert "at most 5 keys" in _message(caught)
    assert not [key for key in keys if key in _message(caught)]


def test_production_does_not_start_without_a_key(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    production = {
        "app_env": "production",
        "app_base_url": "https://codesage.example",
        "github_app_client_id": CLIENT_ID,
        "github_app_private_key_path": app_key_file,
        "github_app_client_secret": DUMMY_CLIENT_SECRET,
        "github_webhook_secret": "w" * 32,
    }

    with pytest.raises(ValidationError) as caught:
        make_settings(**production)
    assert "TOKEN_ENCRYPTION_KEYS is required in production" in _message(caught)
    with pytest.raises(ValidationError):
        make_settings(**production, token_encryption_keys="  ")

    assert make_settings(**production, token_encryption_keys=DUMMY_KEY)


def test_sign_in_counts_as_configured_only_with_a_key(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    github = {
        "github_app_client_id": CLIENT_ID,
        "github_app_private_key_path": app_key_file,
        "github_app_client_secret": DUMMY_CLIENT_SECRET,
    }

    # Tokens that cannot be stored encrypted are not accepted at all.
    assert make_settings(**github).github_sign_in_configured is False
    assert (
        make_settings(
            **github, token_encryption_keys=DUMMY_KEY
        ).github_sign_in_configured
        is True
    )
    assert (
        make_settings(token_encryption_keys=DUMMY_KEY).github_sign_in_configured
        is False
    )


# --- Session lifetimes --------------------------------------------------------------


def test_default_lifetimes(make_settings: SettingsFactory) -> None:
    settings = make_settings()

    assert settings.session_max_age_hours == 7 * 24
    assert settings.session_idle_hours == 24


def test_lifetimes_can_be_shortened(make_settings: SettingsFactory) -> None:
    settings = make_settings(session_max_age_hours=8, session_idle_hours=1)

    assert (settings.session_max_age_hours, settings.session_idle_hours) == (8, 1)
    # Equal is allowed: then only the maximum age matters.
    assert make_settings(session_max_age_hours=8, session_idle_hours=8)


@pytest.mark.parametrize(
    "overrides",
    [
        {"session_max_age_hours": 0},
        {"session_max_age_hours": -1},
        {"session_idle_hours": 0},
        # Not for months: a stolen cookie must stop working by itself.
        {"session_max_age_hours": MAX_SESSION_AGE_HOURS + 1},
        {"session_idle_hours": MAX_SESSION_AGE_HOURS + 1},
        {"session_max_age_hours": "a week"},
    ],
)
def test_lifetimes_outside_the_limits_are_refused(
    make_settings: SettingsFactory, overrides: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        make_settings(**overrides)


def test_idle_time_cannot_exceed_the_maximum_age(
    make_settings: SettingsFactory,
) -> None:
    with pytest.raises(ValidationError) as caught:
        make_settings(session_max_age_hours=12, session_idle_hours=13)

    assert "SESSION_IDLE_HOURS must not exceed SESSION_MAX_AGE_HOURS" in _message(
        caught
    )
    # The default idle time against a shorter maximum age, too.
    with pytest.raises(ValidationError):
        make_settings(session_max_age_hours=12)


def test_maximum_is_thirty_days() -> None:
    assert MAX_SESSION_AGE_HOURS == 720


# --- .env.example and the commands ----------------------------------------------------


def test_env_example_names_the_settings_and_holds_no_key() -> None:
    lines = (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()

    # Present, and empty: the example file never carries a usable key.
    assert "TOKEN_ENCRYPTION_KEYS=" in lines
    assert "SESSION_MAX_AGE_HOURS=168" in lines
    assert "SESSION_IDLE_HOURS=24" in lines


def test_env_example_matches_the_defaults_in_code(
    make_settings: SettingsFactory,
) -> None:
    values = dict(
        line.split("=", 1)
        for line in (REPO_ROOT / ".env.example")
        .read_text(encoding="utf-8")
        .splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    )
    settings = make_settings()

    assert int(values["SESSION_MAX_AGE_HOURS"]) == settings.session_max_age_hours
    assert int(values["SESSION_IDLE_HOURS"]) == settings.session_idle_hours


def test_both_commands_are_poe_tasks() -> None:
    pyproject = (REPO_ROOT / "backend" / "pyproject.toml").read_text(encoding="utf-8")

    assert "python -m app.cli.new_key" in pyproject
    assert "python -m app.cli.rotate_keys" in pyproject
