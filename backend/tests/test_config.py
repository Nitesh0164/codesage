"""Settings: defaults, validation rules and secret handling."""

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from app.core.config import DatabaseSettings, Environment, Settings, get_settings
from app.services.review_quota import QuotaDefaults
from support.database import TEST_DB_SETTINGS
from support.keys import DUMMY_KEY
from support.redis import TEST_REDIS_SETTINGS

SettingsFactory = Callable[..., Settings]

ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"


def test_defaults_match_the_approved_values(make_settings: SettingsFactory) -> None:
    settings = make_settings()

    assert settings.openai_live is False
    assert settings.llm_model == "gpt-6-luna"
    assert settings.llm_reasoning_effort_review == "low"
    assert settings.llm_reasoning_effort_tests == "low"
    assert settings.llm_max_input_tokens_per_call == 12_000
    assert settings.llm_max_output_tokens_per_call == 2_000
    assert settings.llm_max_input_tokens_per_run == 60_000
    assert settings.llm_max_output_tokens_per_run == 12_000
    assert settings.llm_agent_max_steps == 8
    assert settings.budget_global_daily_usd == Decimal("0.40")
    assert settings.budget_global_monthly_usd == Decimal("4.00")
    assert settings.budget_account_monthly_usd == Decimal("0.50")


def test_default_ports_are_the_codesage_ports() -> None:
    # The APPLICATION's defaults: what `poe dev` runs with. Built directly,
    # because make_settings replaces the two services with the test ones.
    # Nothing is connected here; only the numbers are read.
    settings = Settings(postgres_password="p" * 32, redis_password="r" * 32)

    assert (settings.api_host, settings.api_port) == ("127.0.0.1", 8100)
    assert (settings.postgres_host, settings.postgres_port) == ("127.0.0.1", 55432)
    assert (settings.redis_host, settings.redis_port) == ("127.0.0.1", 56379)


def test_make_settings_swaps_only_the_two_services_for_the_test_ones(
    make_settings: SettingsFactory,
) -> None:
    application = Settings(postgres_password="p" * 32, redis_password="r" * 32)
    for_tests = make_settings()

    # A test that names no target gets the throwaway test services ...
    assert for_tests == make_settings(**TEST_DB_SETTINGS, **TEST_REDIS_SETTINGS)
    assert for_tests.postgres_port != application.postgres_port
    assert for_tests.redis_port != application.redis_port
    # ... and every other setting is still the application's own default.
    swapped = {"app_env", *TEST_DB_SETTINGS, *TEST_REDIS_SETTINGS}
    assert for_tests.model_dump(exclude=swapped) == application.model_dump(
        exclude=swapped
    )


def test_environment_variables_override_defaults(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_REASONING_EFFORT_REVIEW", "high")
    monkeypatch.setenv("BUDGET_GLOBAL_DAILY_USD", "0.25")

    settings = make_settings()

    assert settings.llm_reasoning_effort_review == "high"
    assert settings.budget_global_daily_usd == Decimal("0.25")


def test_env_example_agrees_with_the_code_defaults() -> None:
    """.env.example is documentation; it must not drift from the code."""
    documented: dict[str, Any] = {}
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", maxsplit=1)
        if key.lower() in Settings.model_fields and value:
            documented[key.lower()] = value

    defaults = Settings(postgres_password="p" * 32, redis_password="r" * 32)
    from_example = Settings(
        postgres_password="p" * 32, redis_password="r" * 32, **documented
    )

    # Every tunable LLM and budget setting must be documented.
    for name in Settings.model_fields:
        if name.startswith(("llm_", "budget_")) or name == "openai_live":
            assert name in documented, f"{name.upper()} missing from .env.example"
    assert from_example == defaults


def test_dotenv_file_in_the_working_directory_is_not_read_by_tests(
    make_settings: SettingsFactory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".env").write_text("LLM_MODEL=from-a-dotenv-file\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert make_settings().llm_model == "gpt-6-luna"


# --- Rules -------------------------------------------------------------------


@pytest.mark.parametrize("effort", ["xhigh", "max", "", "LOW"])
@pytest.mark.parametrize(
    "field", ["llm_reasoning_effort_review", "llm_reasoning_effort_tests"]
)
def test_reasoning_effort_outside_the_allowed_set_is_rejected(
    make_settings: SettingsFactory, field: str, effort: str
) -> None:
    with pytest.raises(ValidationError):
        make_settings(**{field: effort})


@pytest.mark.parametrize("effort", ["none", "low", "medium", "high"])
def test_allowed_reasoning_efforts_are_accepted(
    make_settings: SettingsFactory, effort: str
) -> None:
    assert make_settings(llm_reasoning_effort_review=effort)


@pytest.mark.parametrize(
    "model", ["gpt-4o-mini", "GPT-4o-mini", "gpt-4o-mini-2024-07-18", "", "   "]
)
def test_forbidden_or_empty_model_is_rejected(
    make_settings: SettingsFactory, model: str
) -> None:
    with pytest.raises(ValidationError):
        make_settings(llm_model=model)


@pytest.mark.parametrize("steps", [0, 9, 100])
def test_agent_steps_outside_one_to_eight_are_rejected(
    make_settings: SettingsFactory, steps: int
) -> None:
    with pytest.raises(ValidationError):
        make_settings(llm_agent_max_steps=steps)


@pytest.mark.parametrize(
    "overrides",
    [
        {"llm_max_input_tokens_per_call": 0},
        {"llm_max_output_tokens_per_call": -1},
        {"budget_global_daily_usd": "0"},
        {"budget_account_monthly_usd": "-0.01"},
        {"api_port": 70000},
    ],
)
def test_non_positive_or_out_of_range_numbers_are_rejected(
    make_settings: SettingsFactory, overrides: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        make_settings(**overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"llm_max_input_tokens_per_call": 60_001},
        {"llm_max_output_tokens_per_call": 12_001},
        {"budget_global_daily_usd": "4.01"},
        {"budget_account_monthly_usd": "4.01"},
    ],
)
def test_a_smaller_scope_may_not_exceed_the_larger_one(
    make_settings: SettingsFactory, overrides: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        make_settings(**overrides)


def test_the_review_quota_is_ten_a_day_and_thirty_a_month(
    make_settings: SettingsFactory,
) -> None:
    settings = make_settings()

    assert (settings.quota_reviews_per_day, settings.quota_reviews_per_month) == (
        10,
        30,
    )


@pytest.mark.parametrize(
    ("day", "month"),
    [
        (11, 10),
        (1, 0),
        (-1, 30),
        (0, -1),
        (10, 10_001),
        (10_001, 10_001),
        ("many", 30),
        (1.5, 30),
        (None, 30),
    ],
)
def test_a_review_quota_that_cannot_be_meant_is_rejected(
    make_settings: SettingsFactory, day: object, month: object
) -> None:
    with pytest.raises(ValidationError):
        make_settings(quota_reviews_per_day=day, quota_reviews_per_month=month)


@pytest.mark.parametrize(
    ("day", "month"), [(0, 0), (0, 30), (30, 30), (10_000, 10_000)]
)
def test_the_limits_of_the_review_quota_are_accepted(
    make_settings: SettingsFactory, day: int, month: int
) -> None:
    settings = make_settings(quota_reviews_per_day=day, quota_reviews_per_month=month)

    assert settings.quota_reviews_per_day == day
    # The service takes whatever the settings let through.
    assert QuotaDefaults(day, month).reviews_per_month == month


def test_settings_are_immutable(make_settings: SettingsFactory) -> None:
    settings = make_settings()

    with pytest.raises(ValidationError):
        settings.openai_live = True  # type: ignore[misc]


def test_docs_are_disabled_in_production(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    production = make_settings(
        app_env=Environment.PRODUCTION,
        github_app_client_id="Iv23liTESTONLY",
        github_app_private_key_path=app_key_file,
        github_webhook_secret="w" * 32,
        app_base_url="https://codesage.example",
        token_encryption_keys=DUMMY_KEY,
    )

    assert make_settings(app_env="local").docs_enabled is True
    assert production.docs_enabled is False


# --- Secrets -----------------------------------------------------------------


@pytest.mark.parametrize("field", ["postgres_password", "redis_password"])
def test_short_password_is_rejected_without_echoing_it(
    make_settings: SettingsFactory, field: str
) -> None:
    short = "short-but-very-recognisable"

    with pytest.raises(ValidationError) as caught:
        make_settings(**{field: short})

    assert "at least 32 characters" in str(caught.value)
    assert short not in str(caught.value)
    assert short not in repr(caught.value.errors(include_input=False))


def test_missing_passwords_are_rejected() -> None:
    with pytest.raises(ValidationError) as caught:
        Settings()

    missing = {error["loc"][0] for error in caught.value.errors()}
    assert missing == {"postgres_password", "redis_password"}


def test_secrets_do_not_appear_when_settings_are_printed(
    make_settings: SettingsFactory,
) -> None:
    settings = make_settings()
    secrets = (
        settings.postgres_password.get_secret_value(),
        settings.redis_password.get_secret_value(),
    )

    for rendering in (repr(settings), str(settings), settings.model_dump_json()):
        for secret in secrets:
            assert secret not in rendering


def test_get_settings_reads_the_environment_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POSTGRES_PASSWORD", "p" * 32)
    monkeypatch.setenv("REDIS_PASSWORD", "r" * 32)

    first = get_settings()
    monkeypatch.setenv("LLM_MODEL", "changed-after-startup")

    assert get_settings() is first
    assert first.llm_model == "gpt-6-luna"


# --- The OpenAI key -----------------------------------------------------------------


@pytest.mark.parametrize("value", ["", "  "])
def test_an_empty_openai_key_means_none(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", value)

    assert make_settings().openai_api_key is None


@pytest.mark.parametrize("value", [None, "", "  "])
def test_live_calls_without_a_key_are_no_mistake_of_the_settings(
    make_settings: SettingsFactory, value: str | None
) -> None:
    """The API shows the switch and has no key. Who needs the key does not start:
    ``test_llm_openai``."""
    settings = make_settings(openai_live=True, openai_api_key=value)
    assert settings.openai_live and settings.openai_api_key is None


def test_the_migrations_need_the_database_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert set(DatabaseSettings.model_fields) == {
        "log_level",
        "log_format",
        "postgres_host",
        "postgres_port",
        "postgres_user",
        "postgres_db",
        "postgres_password",
    }
    with pytest.raises(ValidationError, match="postgres_password"):
        DatabaseSettings()
    monkeypatch.setenv("POSTGRES_PASSWORD", "short")
    with pytest.raises(ValidationError, match="at least 32 characters"):
        DatabaseSettings()
    monkeypatch.setenv("POSTGRES_PASSWORD", "x" * 32)
    # What would be refused as a setting of the application is not even looked at.
    monkeypatch.setenv("APP_ENV", "production")
    assert DatabaseSettings().postgres_db == "codesage"


def test_the_openai_key_is_never_shown(make_settings: SettingsFactory) -> None:
    key = "KEY-MARKER-5d12"
    settings = make_settings(openai_live=True, openai_api_key=key)

    assert settings.openai_api_key is not None
    assert settings.openai_api_key.get_secret_value() == key
    assert key not in repr(settings)
    with pytest.raises(ValidationError) as caught:
        make_settings(openai_live=True, openai_api_key=key, llm_model="")
    assert key not in str(caught.value)


def test_a_key_alone_does_not_switch_real_calls_on(
    make_settings: SettingsFactory,
) -> None:
    # DUMMY, TEST-ONLY VALUE - not a secret.
    # pragma: allowlist nextline secret
    assert make_settings(openai_api_key="KEY-MARKER-5d12").openai_live is False


def test_env_example_has_the_openai_key_and_no_value() -> None:
    lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
    assert "OPENAI_API_KEY=" in lines
