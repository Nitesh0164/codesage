"""Application settings: read from the environment, validated at startup.

Every value has a type and, where it matters, a rule. A wrong value stops the
process before it serves a single request ("fail fast"), instead of failing
later in the middle of a review.

Secrets are ``SecretStr``: printing or logging the settings object shows
``**********`` instead of the value.
"""

from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Same minimum the containers enforce in docker-compose.yml.
MIN_PASSWORD_LENGTH = 32

# CLAUDE.md: the agent may take at most 8 tool steps.
MAX_AGENT_STEPS = 8

# CLAUDE.md: never gpt-4o-mini (it shuts down on 14 Jan 2027).
FORBIDDEN_MODEL_PREFIXES = ("gpt-4o-mini",)


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    PRODUCTION = "production"


LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
LogFormat = Literal["console", "json"]

# `xhigh` and `max` are not in this list, so pydantic rejects them.
ReasoningEffort = Literal["none", "low", "medium", "high"]

Port = Annotated[int, Field(ge=1, le=65535)]
TokenLimit = Annotated[int, Field(gt=0)]
UsdAmount = Annotated[Decimal, Field(gt=0)]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # Looked up relative to the working directory. `uv run poe dev` runs
        # in the repository root, where .env lives. In production there is no
        # file; the values come from real environment variables.
        env_file=".env",
        env_file_encoding="utf-8",
        # .env also holds variables only Docker Compose uses. Ignore them.
        extra="ignore",
        # Validation errors must never print the rejected value: it could be
        # a password.
        hide_input_in_errors=True,
        # Settings never change after startup.
        frozen=True,
    )

    # --- Application ---------------------------------------------------------
    app_env: Environment = Environment.LOCAL
    log_level: LogLevel = "INFO"
    log_format: LogFormat = "console"
    api_host: str = "127.0.0.1"
    api_port: Port = 8100

    # --- PostgreSQL ----------------------------------------------------------
    postgres_host: str = "127.0.0.1"
    postgres_port: Port = 55432
    postgres_user: str = "codesage"
    postgres_db: str = "codesage"
    postgres_password: SecretStr

    # --- Redis ---------------------------------------------------------------
    redis_host: str = "127.0.0.1"
    redis_port: Port = 56379
    redis_password: SecretStr

    # --- LLM -----------------------------------------------------------------
    # False = no request can reach OpenAI. Only the project owner changes it.
    openai_live: bool = False
    llm_model: str = "gpt-6-luna"
    llm_reasoning_effort_review: ReasoningEffort = "low"
    llm_reasoning_effort_tests: ReasoningEffort = "low"
    llm_max_input_tokens_per_call: TokenLimit = 12_000
    llm_max_output_tokens_per_call: TokenLimit = 2_000
    llm_max_input_tokens_per_run: TokenLimit = 60_000
    llm_max_output_tokens_per_run: TokenLimit = 12_000
    llm_agent_max_steps: Annotated[int, Field(ge=1, le=MAX_AGENT_STEPS)] = 8

    # --- Budgets (US dollars) --------------------------------------------------
    # Decimal, not float: 0.1 + 0.2 is not 0.3 in floating point, and money
    # must add up exactly.
    budget_global_daily_usd: UsdAmount = Decimal("0.40")
    budget_global_monthly_usd: UsdAmount = Decimal("4.00")
    budget_account_monthly_usd: UsdAmount = Decimal("0.50")

    @field_validator("postgres_password", "redis_password")
    @classmethod
    def _password_is_long_enough(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < MIN_PASSWORD_LENGTH:
            # The message names the rule, never the value.
            raise ValueError(f"must be at least {MIN_PASSWORD_LENGTH} characters")
        return value

    @field_validator("llm_model")
    @classmethod
    def _model_is_allowed(cls, value: str) -> str:
        model = value.strip()
        if not model:
            raise ValueError("must not be empty")
        if model.lower().startswith(FORBIDDEN_MODEL_PREFIXES):
            raise ValueError("gpt-4o-mini is not allowed")
        return model

    @model_validator(mode="after")
    def _limits_are_consistent(self) -> Self:
        """Rules that compare two settings with each other."""
        if self.llm_max_input_tokens_per_call > self.llm_max_input_tokens_per_run:
            raise ValueError(
                "LLM_MAX_INPUT_TOKENS_PER_CALL must not exceed "
                "LLM_MAX_INPUT_TOKENS_PER_RUN"
            )
        if self.llm_max_output_tokens_per_call > self.llm_max_output_tokens_per_run:
            raise ValueError(
                "LLM_MAX_OUTPUT_TOKENS_PER_CALL must not exceed "
                "LLM_MAX_OUTPUT_TOKENS_PER_RUN"
            )
        if self.budget_global_daily_usd > self.budget_global_monthly_usd:
            raise ValueError(
                "BUDGET_GLOBAL_DAILY_USD must not exceed BUDGET_GLOBAL_MONTHLY_USD"
            )
        if self.budget_account_monthly_usd > self.budget_global_monthly_usd:
            raise ValueError(
                "BUDGET_ACCOUNT_MONTHLY_USD must not exceed BUDGET_GLOBAL_MONTHLY_USD"
            )
        return self

    @property
    def docs_enabled(self) -> bool:
        """Interactive API docs are a development tool, not a public page."""
        return self.app_env is not Environment.PRODUCTION


@lru_cache
def get_settings() -> Settings:
    """Build the settings once per process and reuse them.

    Nothing is read at import time: the environment is only touched when this
    function is first called.
    """
    return Settings()
