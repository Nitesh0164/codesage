"""Application settings: read from the environment, validated at startup.

Every value has a type and, where it matters, a rule. A wrong value stops the
process before it serves a single request ("fail fast"), instead of failing
later in the middle of a review.

Secrets are ``SecretStr``: printing or logging the settings object shows
``**********`` instead of the value.
"""

import base64
import binascii
import ipaddress
import re
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.consent_text import LATEST_VERSION, is_known_version

# Same minimum the containers enforce in docker-compose.yml.
MIN_PASSWORD_LENGTH = 32

# A demo. A larger number is a typing mistake.
MAX_REVIEW_QUOTA = 10_000

# CLAUDE.md: the agent may take at most 8 tool steps.
MAX_AGENT_STEPS = 8

# CLAUDE.md: never gpt-4o-mini (it shuts down on 14 Jan 2027).
FORBIDDEN_MODEL_PREFIXES = ("gpt-4o-mini",)

# A webhook secret is the only thing that proves a request comes from GitHub.
MIN_WEBHOOK_SECRET_LENGTH = 32

# GitHub never sends more than 25 MB; our own limit must stay below that.
MAX_WEBHOOK_BODY_BYTES = 25 * 1024 * 1024

# GitHub's client secrets are 40 characters. Anything much shorter is a typo
# or a placeholder.
MIN_CLIENT_SECRET_LENGTH = 20

# The path GitHub sends the browser back to after "Sign in with GitHub". It
# is registered at GitHub as part of the callback URL and must not move.
OAUTH_CALLBACK_PATH = "/auth/github/callback"

# A Fernet key is 32 random bytes written as URL-safe base64: 44 characters.
FERNET_KEY_BYTES = 32
# The first key encrypts, the others only decrypt what older keys wrote.
# More than a few at once means old keys were never removed.
MAX_ENCRYPTION_KEYS = 5

# How long a login session may last at most, whatever the setting says.
MAX_SESSION_AGE_HOURS = 30 * 24

# A GitHub App client id looks like "Iv23liAbCdEf..."; a numeric app id is
# accepted by GitHub as well.
# A demo with a handful of operators. A long list is a mistake.
MAX_ADMIN_GITHUB_IDS = 20
# The largest value a BIGINT column can hold.
MAX_DATABASE_ID = 2**63 - 1
_GITHUB_ID = re.compile(r"[1-9][0-9]{0,18}")

# As in the address of its page: https://github.com/apps/<slug>.
_GITHUB_APP_SLUG = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")
_GITHUB_CLIENT_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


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


class DatabaseSettings(BaseSettings):
    """What is needed to reach PostgreSQL, and nothing else. All that the migrations
    get: they have no use for the key of the App or any other secret."""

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

    log_level: LogLevel = "INFO"
    log_format: LogFormat = "console"

    # --- PostgreSQL ----------------------------------------------------------
    postgres_host: str = "127.0.0.1"
    postgres_port: Port = 55432
    postgres_user: str = "codesage"
    postgres_db: str = "codesage"
    postgres_password: SecretStr

    @field_validator("postgres_password", "redis_password", check_fields=False)
    @classmethod
    def _password_is_long_enough(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < MIN_PASSWORD_LENGTH:
            # The message names the rule, never the value.
            raise ValueError(f"must be at least {MIN_PASSWORD_LENGTH} characters")
        return value


class Settings(DatabaseSettings):
    # --- Application ---------------------------------------------------------
    app_env: Environment = Environment.LOCAL
    api_host: str = "127.0.0.1"
    api_port: Port = 8100

    # --- Redis ---------------------------------------------------------------
    redis_host: str = "127.0.0.1"
    redis_port: Port = 56379
    redis_password: SecretStr

    # --- LLM -----------------------------------------------------------------
    # False = no request can reach OpenAI. Only the project owner changes it.
    openai_live: bool = False
    # Only the owner puts one in. Alone it does nothing: see openai_live.
    # Only the two workers that call the model have it. That it is missing where it is
    # needed is found when they start (app.llm.openai_provider.build_live_provider).
    openai_api_key: SecretStr | None = None
    llm_model: str = "gpt-6-luna"
    llm_reasoning_effort_review: ReasoningEffort = "low"
    llm_reasoning_effort_tests: ReasoningEffort = "low"
    llm_max_input_tokens_per_call: TokenLimit = 12_000
    llm_max_output_tokens_per_call: TokenLimit = 2_000
    llm_max_input_tokens_per_run: TokenLimit = 60_000
    llm_max_output_tokens_per_run: TokenLimit = 12_000
    llm_agent_max_steps: Annotated[int, Field(ge=1, le=MAX_AGENT_STEPS)] = 8

    # --- Traces (Langfuse) -----------------------------------------------------
    # All three or none. None = nothing is sent. What is sent per model call are
    # numbers and fixed words, never code (see app.llm.tracing).
    langfuse_host: str | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None

    # --- Budgets (US dollars) --------------------------------------------------
    # Decimal, not float: 0.1 + 0.2 is not 0.3 in floating point, and money
    # must add up exactly.
    budget_global_daily_usd: UsdAmount = Decimal("0.40")
    budget_global_monthly_usd: UsdAmount = Decimal("4.00")
    budget_account_monthly_usd: UsdAmount = Decimal("0.50")

    # --- GitHub App ----------------------------------------------------------
    # Both or neither. Without them the app runs, but cannot talk to GitHub.
    # The client id is public. The private key is NOT a setting: only the
    # path of its file is, and that file must live outside the repository.
    github_app_client_id: str | None = None
    github_app_private_key_path: Path | None = None
    # The public name of the App in its address. Only for the link that installs it;
    # without it the frontend shows no link.
    github_app_slug: str | None = None

    # --- Sign in with GitHub ---------------------------------------------------
    # The App's client secret proves to GitHub that a sign-in request comes
    # from CodeSage. Empty = the sign-in routes answer 503.
    github_app_client_secret: SecretStr | None = None
    # The address the BROWSER uses to reach CodeSage (scheme, host, port).
    # The callback URL and every redirect after sign-in are built from it,
    # never from a request header.
    app_base_url: str = "http://127.0.0.1:5174"
    # The address of the one proxy in front of the API (production: Caddy). Only what
    # comes from there is believed when it says who the caller is, see
    # ``app.api.rate_limits``. Empty = no proxy, and that header is never read.
    trusted_proxy_ip: str | None = None
    # Sign-in exists on this machine only. This opens it in production, and only the
    # owner does that, after the checks in docs/deploy.md. It does nothing anywhere
    # else, and without the proxy above CodeSage does not start with it.
    public_sign_in_enabled: bool = False

    # --- Stored user tokens and login sessions ---------------------------------
    # One or more Fernet keys, separated by commas. The FIRST encrypts the
    # GitHub tokens of signed-in users; all of them can decrypt. Empty = the
    # sign-in routes answer 503 (nobody signs in without safe storage).
    token_encryption_keys: SecretStr | None = None
    # A session ends this long after sign-in, used or not.
    session_max_age_hours: Annotated[int, Field(ge=1, le=MAX_SESSION_AGE_HOURS)] = (
        7 * 24
    )
    # A session that was not used for this long ends as well.
    session_idle_hours: Annotated[int, Field(ge=1, le=MAX_SESSION_AGE_HOURS)] = 24

    # --- Access sync -----------------------------------------------------------
    # How often CodeSage asks GitHub again which repositories a signed-in
    # user may see.
    access_sync_interval_minutes: Annotated[int, Field(ge=5, le=60)] = 15
    # A user's access counts only while their last complete sync is younger
    # than this. Older = no access, until a sync succeeds ("fail closed").
    access_max_age_minutes: Annotated[int, Field(ge=10, le=240)] = 45

    # --- Administrators --------------------------------------------------------
    # The numeric GitHub user ids of the administrators, separated by
    # commas. The ONLY source of admin rights: there is no admin flag in the
    # database and no route that grants it. Empty = nobody is an admin.
    # Ids, not login names: a login name can be changed and taken by
    # somebody else, the id of an account never changes.
    admin_github_ids: str = ""

    # --- Consent ---------------------------------------------------------------
    # Which consent text is shown, and the only one whose acceptance counts.
    # Must name a text registered in app.core.consent_text. Consent given
    # for any other version is worth nothing: changing this value switches
    # reviews off everywhere until an administrator accepts the new text.
    consent_text_version: str = LATEST_VERSION
    # Before consent is given or withdrawn, GitHub is asked whether the
    # user administers the repository: one request per 100 repositories of
    # the installation, until the repository shows up. A check that would
    # need more requests than this is not made; the answer is then "could
    # not be verified", never a guess.
    consent_check_max_requests: Annotated[int, Field(ge=1, le=50)] = 10

    # --- Review quota ----------------------------------------------------------
    # Accepted reviews per GitHub account and UTC day / month, unless
    # ``account_quotas`` says something else for it. Zero: no reviews.
    quota_reviews_per_day: Annotated[int, Field(ge=0, le=MAX_REVIEW_QUOTA)] = 10
    quota_reviews_per_month: Annotated[int, Field(ge=0, le=MAX_REVIEW_QUOTA)] = 30

    # --- Size of a pull request --------------------------------------------------
    # For the files that are reviewed (Python, not generated, no secrets). Above
    # one of them nothing is reviewed, and the author is told.
    review_max_files: Annotated[int, Field(ge=1, le=100)] = 20
    review_max_changed_lines: Annotated[int, Field(ge=1, le=10_000)] = 1_000
    review_max_diff_bytes: Annotated[int, Field(ge=1, le=1_000_000)] = 100_000

    # --- Tests for a pull request --------------------------------------------------
    # After a finished review the model writes tests for the changed functions, with
    # what the review left of the tokens of its run. Each one is a paid call.
    review_generate_tests: bool = False

    # --- GitHub webhooks -------------------------------------------------------
    # The shared secret GitHub signs every delivery with. Empty = the webhook
    # endpoint answers 503 and accepts nothing.
    github_webhook_secret: SecretStr | None = None
    # A request body larger than this is refused while it is being read.
    webhook_max_body_bytes: Annotated[
        int, Field(ge=1024, le=MAX_WEBHOOK_BODY_BYTES)
    ] = 1024 * 1024

    @field_validator(
        "openai_api_key",
        "langfuse_host",
        "langfuse_public_key",
        "langfuse_secret_key",
        "github_app_client_id",
        "github_app_private_key_path",
        "github_app_slug",
        "trusted_proxy_ip",
        "github_app_client_secret",
        "github_webhook_secret",
        "token_encryption_keys",
        mode="before",
    )
    @classmethod
    def _blank_means_not_set(cls, value: object) -> object:
        # `NAME=` in .env arrives as an empty string, which must mean "not
        # set" (an empty path would otherwise become the current directory).
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("github_app_client_id")
    @classmethod
    def _client_id_looks_valid(cls, value: str | None) -> str | None:
        if value is not None and not _GITHUB_CLIENT_ID.fullmatch(value):
            raise ValueError("may only contain letters, digits, dots and dashes")
        return value

    @field_validator("github_app_slug")
    @classmethod
    def _slug_looks_valid(cls, value: str | None) -> str | None:
        if value is not None and (
            len(value) > 100 or not _GITHUB_APP_SLUG.fullmatch(value)
        ):
            raise ValueError("may only contain letters, digits and single hyphens")
        return value

    @field_validator("trusted_proxy_ip")
    @classmethod
    def _proxy_is_one_address(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            address = ipaddress.ip_address(value.strip())
        except ValueError:
            # A name or a network could be somebody else tomorrow.
            raise ValueError("must be one IP address") from None
        if address.is_unspecified or address.is_multicast:
            raise ValueError("must be the address of one machine")
        return str(address)

    @field_validator("github_app_private_key_path")
    @classmethod
    def _key_path_is_absolute(cls, value: Path | None) -> Path | None:
        # Only the shape is checked here. Reading and validating the file is
        # the job of app.github.app_key, at startup.
        if value is not None and not value.expanduser().is_absolute():
            raise ValueError("must be an absolute path")
        return value

    @field_validator("github_app_client_secret")
    @classmethod
    def _client_secret_is_long_enough(cls, value: SecretStr | None) -> SecretStr | None:
        too_short = (
            value is not None
            and len(value.get_secret_value()) < MIN_CLIENT_SECRET_LENGTH
        )
        if too_short:
            # The message names the rule, never the value.
            raise ValueError(f"must be at least {MIN_CLIENT_SECRET_LENGTH} characters")
        return value

    @field_validator("token_encryption_keys")
    @classmethod
    def _encryption_keys_are_fernet_keys(
        cls, value: SecretStr | None
    ) -> SecretStr | None:
        if value is None:
            return None
        keys = [part.strip() for part in value.get_secret_value().split(",")]
        # Every message names the rule, never a key or a part of one.
        if any(not key for key in keys):
            raise ValueError("must not contain an empty entry between commas")
        if len(keys) > MAX_ENCRYPTION_KEYS:
            raise ValueError(f"must hold at most {MAX_ENCRYPTION_KEYS} keys")
        if len(set(keys)) != len(keys):
            raise ValueError("must not contain the same key twice")
        if not all(_is_fernet_key(key) for key in keys):
            raise ValueError(
                "every key must be 32 bytes in URL-safe base64 (44 characters); "
                "create one with `uv run poe new-encryption-key`"
            )
        # Stored without the spaces around the commas.
        return SecretStr(",".join(keys))

    @field_validator("admin_github_ids")
    @classmethod
    def _admin_ids_are_github_ids(cls, value: str) -> str:
        if not value.strip():
            return ""
        parts = [part.strip() for part in value.split(",")]
        if any(not part for part in parts):
            raise ValueError("must not contain an empty entry between commas")
        if len(parts) > MAX_ADMIN_GITHUB_IDS:
            raise ValueError(f"must hold at most {MAX_ADMIN_GITHUB_IDS} ids")
        # Digits only, no sign, no leading zero: one spelling per id.
        if not all(_GITHUB_ID.fullmatch(part) for part in parts):
            raise ValueError(
                "every entry must be a numeric GitHub user id (not a login name)"
            )
        if any(int(part) > MAX_DATABASE_ID for part in parts):
            raise ValueError("every entry must be a numeric GitHub user id")
        if len(set(parts)) != len(parts):
            raise ValueError("must not contain the same id twice")
        # Stored without the spaces around the commas.
        return ",".join(parts)

    @field_validator("consent_text_version")
    @classmethod
    def _consent_text_exists(cls, value: str) -> str:
        version = value.strip()
        if not is_known_version(version):
            # The value is not echoed: start-up errors end up in logs.
            raise ValueError("names no registered consent text (see consent_text.py)")
        return version

    @field_validator("app_base_url", "langfuse_host")
    @classmethod
    def _is_an_origin(cls, value: str | None) -> str | None:
        """Scheme, host and port only, and https unless it is this machine."""
        if value is None:
            return None
        text = value.strip()
        if not text.isascii() or any(c.isspace() or not c.isprintable() for c in text):
            raise ValueError("must not contain spaces or control characters")
        try:
            parts = urlsplit(text)
            port = parts.port
        except ValueError:
            raise ValueError("is not a valid URL") from None
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("must start with http:// or https:// and name a host")
        if parts.username is not None or parts.password is not None:
            raise ValueError("must not contain a user name or password")
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise ValueError("must not contain a path, query or fragment")
        if parts.scheme == "http" and not _is_loopback(parts.hostname):
            raise ValueError("must use https (http is for 127.0.0.1 and localhost)")
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        # Stored without a trailing slash, so paths can simply be appended.
        return f"{parts.scheme}://{host}" + (f":{port}" if port else "")

    @field_validator("github_webhook_secret")
    @classmethod
    def _webhook_secret_is_long_enough(
        cls, value: SecretStr | None
    ) -> SecretStr | None:
        too_short = (
            value is not None
            and len(value.get_secret_value()) < MIN_WEBHOOK_SECRET_LENGTH
        )
        if too_short:
            # The message names the rule, never the value.
            raise ValueError(f"must be at least {MIN_WEBHOOK_SECRET_LENGTH} characters")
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
    def _a_day_has_no_more_reviews_than_its_month(self) -> Self:
        if self.quota_reviews_per_day > self.quota_reviews_per_month:
            raise ValueError("quota_reviews_per_day is more than a month has")
        return self

    @model_validator(mode="after")
    def _langfuse_is_complete(self) -> Self:
        parts = (self.langfuse_host, self.langfuse_public_key, self.langfuse_secret_key)
        if None in parts and any(part is not None for part in parts):
            raise ValueError(
                "LANGFUSE_HOST, LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY must be "
                "set together"
            )
        return self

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
        if (self.github_app_client_id is None) != (
            self.github_app_private_key_path is None
        ):
            raise ValueError(
                "GITHUB_APP_CLIENT_ID and GITHUB_APP_PRIVATE_KEY_PATH must be "
                "set together"
            )
        if self.app_env is Environment.PRODUCTION and not self.github_app_configured:
            raise ValueError(
                "GITHUB_APP_CLIENT_ID and GITHUB_APP_PRIVATE_KEY_PATH are "
                "required in production"
            )
        in_production = self.app_env is Environment.PRODUCTION
        if in_production and self.github_webhook_secret is None:
            raise ValueError("GITHUB_WEBHOOK_SECRET is required in production")
        if self.github_app_client_secret is not None and (
            self.github_app_client_id is None
        ):
            raise ValueError(
                "GITHUB_APP_CLIENT_SECRET needs GITHUB_APP_CLIENT_ID as well"
            )
        if in_production and not self.app_base_url.startswith("https://"):
            raise ValueError("APP_BASE_URL must use https in production")
        if in_production and self.token_encryption_keys is None:
            raise ValueError("TOKEN_ENCRYPTION_KEYS is required in production")
        if self.public_sign_in_enabled and not (
            in_production
            and self.trusted_proxy_ip is not None
            and self.app_base_url.startswith("https://")
        ):
            raise ValueError(
                "PUBLIC_SIGN_IN_ENABLED=true needs APP_ENV=production, "
                "TRUSTED_PROXY_IP and an APP_BASE_URL with https"
            )
        if self.session_idle_hours > self.session_max_age_hours:
            raise ValueError("SESSION_IDLE_HOURS must not exceed SESSION_MAX_AGE_HOURS")
        if self.access_max_age_minutes < 2 * self.access_sync_interval_minutes:
            # One failed sync must not cost a user their access.
            raise ValueError(
                "ACCESS_MAX_AGE_MINUTES must be at least twice "
                "ACCESS_SYNC_INTERVAL_MINUTES"
            )
        return self

    @property
    def github_app_configured(self) -> bool:
        return (
            self.github_app_client_id is not None
            and self.github_app_private_key_path is not None
        )

    @property
    def github_sign_in_configured(self) -> bool:
        """Client id, client secret and a key to encrypt stored tokens."""
        return (
            self.github_app_client_id is not None
            and self.github_app_client_secret is not None
            and self.token_encryption_keys is not None
        )

    def encryption_keys(self) -> tuple[str, ...]:
        """The Fernet keys, first = the one that encrypts. Empty if not set.

        A method, not a field: the keys leave the ``SecretStr`` only where
        the cipher is built, and never show up when settings are printed.
        """
        if self.token_encryption_keys is None:
            return ()
        return tuple(self.token_encryption_keys.get_secret_value().split(","))

    def admin_ids(self) -> frozenset[int]:
        """The GitHub user ids of the administrators. Empty = no admin."""
        if not self.admin_github_ids:
            return frozenset()
        return frozenset(int(part) for part in self.admin_github_ids.split(","))

    @property
    def base_url_is_loopback(self) -> bool:
        """True if the browser reaches CodeSage on this machine only."""
        return _is_loopback(urlsplit(self.app_base_url).hostname or "")

    @property
    def sign_in_allowed_here(self) -> bool:
        """Sign-in is local-only until the owner opens it.

        The sign-in routes are open to anyone who can reach them, so they
        exist only where "anyone" means the developer: not in production,
        and only when the browser address is this machine.

        In production they exist if ``PUBLIC_SIGN_IN_ENABLED`` says so, a
        switch of its own: nothing else opens them by the way. It is refused
        without a trusted proxy (they are rate limited by address, and every
        address would be the proxy's) and without https.
        """
        if self.app_env is Environment.PRODUCTION:
            return self.public_sign_in_enabled
        return self.base_url_is_loopback

    @property
    def oauth_callback_url(self) -> str:
        """The exact URL registered at GitHub as "Callback URL"."""
        return self.app_base_url + OAUTH_CALLBACK_PATH

    @property
    def secure_cookies(self) -> bool:
        """Cookies get the ``Secure`` flag: always in production, and
        wherever the browser address is https."""
        return self.app_env is Environment.PRODUCTION or self.app_base_url.startswith(
            "https://"
        )

    @property
    def docs_enabled(self) -> bool:
        """Interactive API docs are a development tool, not a public page."""
        return self.app_env is not Environment.PRODUCTION


def _is_fernet_key(value: str) -> bool:
    try:
        raw = base64.urlsafe_b64decode(value.encode("ascii"))
    except (binascii.Error, ValueError):
        return False
    # Decoding ignores some malformed input; encoding it again must give
    # exactly the text that was configured.
    return (
        len(raw) == FERNET_KEY_BYTES
        and base64.urlsafe_b64encode(raw).decode("ascii") == value
    )


def _is_loopback(host: str) -> bool:
    """127.0.0.0/8, ::1 or the name ``localhost``."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@lru_cache
def get_settings() -> Settings:
    """Build the settings once per process and reuse them.

    Nothing is read at import time: the environment is only touched when this
    function is first called.
    """
    return Settings()
