"""Settings, wiring and guards of "Sign in with GitHub".

The guard tests read the source and fail when a rule is broken, so a later
change cannot quietly weaken one.
"""

import ast
import io
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import deps
from app.api.routes import auth as auth_routes
from app.core.config import MIN_CLIENT_SECRET_LENGTH, OAUTH_CALLBACK_PATH, Settings
from app.core.errors import ServiceUnavailableError
from app.core.logging import configure_logging
from app.github import check
from app.main import create_app
from app.services.accounts import LoginRecorder, build_login_service
from app.services.login import GitHubLoginService
from support.keys import DUMMY_KEY, DUMMY_OLD_KEY
from support.oauth import CLIENT_ID, DUMMY_CLIENT_SECRET

SettingsFactory = Callable[..., Settings]

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
SOURCE_DIR = BACKEND_DIR / "src" / "app"
ENV_EXAMPLE = REPO_ROOT / ".env.example"
VITE_CONFIG = REPO_ROOT / "frontend" / "vite.config.ts"

SIGN_IN_MODULES = (
    "auth/pkce.py",
    "auth/redirects.py",
    "auth/state_store.py",
    "github/oauth.py",
    "services/login.py",
    "api/routes/auth.py",
)


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
    return names


# --- The browser address -----------------------------------------------------


def test_default_address_is_the_local_frontend(make_settings: SettingsFactory) -> None:
    settings = make_settings()

    assert settings.app_base_url == "http://127.0.0.1:5174"
    assert settings.oauth_callback_url == ("http://127.0.0.1:5174/auth/github/callback")
    assert OAUTH_CALLBACK_PATH == "/auth/github/callback"


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        ("http://127.0.0.1:5174", "http://127.0.0.1:5174"),
        ("http://127.0.0.1:5174/", "http://127.0.0.1:5174"),
        ("  http://localhost:5174  ", "http://localhost:5174"),
        ("http://[::1]:5174", "http://[::1]:5174"),
        ("https://codesage.example", "https://codesage.example"),
        ("https://CodeSage.Example:8443/", "https://codesage.example:8443"),
    ],
)
def test_address_is_stored_as_a_bare_origin(
    make_settings: SettingsFactory, given: str, stored: str
) -> None:
    assert make_settings(app_base_url=given).app_base_url == stored


@pytest.mark.parametrize(
    "value",
    [
        "",
        "codesage.example",
        "//codesage.example",
        "ftp://codesage.example",
        "javascript:alert(1)",
        # http is for this machine only.
        "http://codesage.example",
        "http://192.168.1.10:5174",
        "http://127.0.0.1.evil.example",
        "http://localhost.evil.example",
        # Nothing but scheme, host and port.
        "https://codesage.example/app",
        "https://codesage.example/?x=1",
        "https://codesage.example/#top",
        # DUMMY, TEST-ONLY VALUE - not a credential: a made-up address that
        # the settings must REJECT.
        # pragma: allowlist nextline secret
        "https://user:pw@codesage.example",
        "https://user@codesage.example",
        "https://codesage.example:notaport",
        "https://codesage.example:99999",
        "https://",
        "https://code sage.example",
        "https://code\nsage.example",
        "https://codesage.example\t/",
        "https://codesage.example\\@evil.example",
        "https://c\u00f6desage.example",
    ],
)
def test_other_addresses_are_rejected_without_echoing_them(
    make_settings: SettingsFactory, value: str
) -> None:
    with pytest.raises(ValidationError) as caught:
        make_settings(app_base_url=value)

    assert "app_base_url" in str(caught.value)
    if len(value) > 8:
        assert value not in str(caught.value)


def test_production_requires_https(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    production = {
        "app_env": "production",
        "github_app_client_id": CLIENT_ID,
        "github_app_private_key_path": app_key_file,
        "github_webhook_secret": "w" * 32,
        "token_encryption_keys": DUMMY_KEY,
    }

    # The default is the local http address: production must set its own.
    with pytest.raises(ValidationError, match="APP_BASE_URL must use https"):
        make_settings(**production)
    with pytest.raises(ValidationError, match="APP_BASE_URL must use https"):
        make_settings(**production, app_base_url="http://127.0.0.1:5174")
    assert make_settings(**production, app_base_url="https://codesage.example")


# --- The client secret ---------------------------------------------------------


def test_client_secret_is_optional_and_blank_means_not_set(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    assert make_settings().github_sign_in_configured is False
    blank = make_settings(github_app_client_secret="   ")
    assert blank.github_app_client_secret is None
    configured = make_settings(
        github_app_client_id=CLIENT_ID,
        github_app_private_key_path=app_key_file,
        github_app_client_secret=DUMMY_CLIENT_SECRET,
        token_encryption_keys=DUMMY_KEY,
    )
    assert configured.github_sign_in_configured is True


def test_client_secret_is_hidden_and_checked_for_length(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    settings = make_settings(
        github_app_client_id=CLIENT_ID,
        github_app_private_key_path=app_key_file,
        github_app_client_secret=DUMMY_CLIENT_SECRET,
        token_encryption_keys=DUMMY_KEY,
    )
    for text in (repr(settings), str(settings), settings.model_dump_json()):
        assert DUMMY_CLIENT_SECRET not in text

    short = "s" * (MIN_CLIENT_SECRET_LENGTH - 1)
    with pytest.raises(ValidationError) as caught:
        make_settings(github_app_client_secret=short)
    assert "at least 20 characters" in str(caught.value)
    assert short not in str(caught.value)


def test_client_secret_needs_the_client_id(make_settings: SettingsFactory) -> None:
    with pytest.raises(ValidationError, match="needs GITHUB_APP_CLIENT_ID"):
        make_settings(github_app_client_secret=DUMMY_CLIENT_SECRET)


# --- Cookies and the local-only gate ---------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "secure"),
    [
        ({}, False),
        ({"app_base_url": "http://localhost:5174"}, False),
        ({"app_base_url": "https://localhost:5174"}, True),
        ({"app_base_url": "https://codesage.example"}, True),
    ],
)
def test_cookies_are_secure_wherever_the_address_is_https(
    make_settings: SettingsFactory, overrides: dict[str, str], secure: bool
) -> None:
    assert make_settings(**overrides).secure_cookies is secure


def test_cookies_are_always_secure_in_production(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    production = make_settings(
        app_env="production",
        github_app_client_id=CLIENT_ID,
        github_app_private_key_path=app_key_file,
        github_webhook_secret="w" * 32,
        token_encryption_keys=DUMMY_KEY,
        app_base_url="https://codesage.example",
    )

    assert production.secure_cookies is True
    assert production.sign_in_allowed_here is False

    class Request:
        class app:  # noqa: N801
            class state:  # noqa: N801
                settings = production

    cookie = deps.get_state_cookie(Request())  # type: ignore[arg-type]
    assert (cookie.name, cookie.secure) == ("__Host-codesage_oauth", True)


def test_secure_does_not_depend_on_the_address_alone() -> None:
    # Read from the source: production is secure whatever the address says.
    source = (SOURCE_DIR / "core" / "config.py").read_text(encoding="utf-8")
    body = source.split("def secure_cookies(self)")[1].split("@property")[0]

    assert "Environment.PRODUCTION" in body


@pytest.mark.parametrize(
    ("overrides", "allowed"),
    [
        ({"app_env": "local"}, True),
        ({"app_env": "test"}, True),
        ({"app_base_url": "http://localhost:5174"}, True),
        ({"app_base_url": "https://localhost:5174"}, True),
        # Any address that is not this machine.
        ({"app_base_url": "https://codesage.example"}, False),
        ({"app_base_url": "https://10.0.0.5"}, False),
    ],
)
def test_sign_in_is_local_only_for_now(
    make_settings: SettingsFactory, overrides: dict[str, str], allowed: bool
) -> None:
    assert make_settings(**overrides).sign_in_allowed_here is allowed


def test_production_is_never_local_whatever_its_address(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    production = make_settings(
        app_env="production",
        github_app_client_id=CLIENT_ID,
        github_app_private_key_path=app_key_file,
        github_webhook_secret="w" * 32,
        token_encryption_keys=DUMMY_KEY,
        # A loopback address does not make production "local".
        app_base_url="https://localhost",
    )

    assert production.base_url_is_loopback is True
    assert production.sign_in_allowed_here is False


def _production(key: Path, **changes: Any) -> dict[str, Any]:
    return {
        "app_env": "production",
        "github_app_client_id": CLIENT_ID,
        "github_app_private_key_path": key,
        "github_webhook_secret": "w" * 32,
        "token_encryption_keys": DUMMY_KEY,
        "app_base_url": "https://codesage.example",
        **changes,
    }


def test_naming_a_proxy_opens_no_sign_in(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    assert make_settings().public_sign_in_enabled is False
    behind = make_settings(**_production(app_key_file, trusted_proxy_ip="172.30.241.2"))
    assert behind.sign_in_allowed_here is False
    # And nothing changes where there is no production.
    for address, allowed in (
        ("http://127.0.0.1:5174", True),
        ("https://codesage.example", False),
    ):
        here = make_settings(app_base_url=address, trusted_proxy_ip="172.30.241.2")
        assert here.sign_in_allowed_here is allowed


def test_only_its_own_switch_opens_sign_in_in_production(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    opened = _production(
        app_key_file, trusted_proxy_ip="172.30.241.2", public_sign_in_enabled=True
    )
    assert make_settings(**opened).sign_in_allowed_here is True
    # Without one of the others nothing starts.
    for missing in (
        {"trusted_proxy_ip": None},
        {"trusted_proxy_ip": ""},
        {"app_env": "local"},
        {"app_env": "test"},
    ):
        with pytest.raises(ValidationError, match="PUBLIC_SIGN_IN_ENABLED=true needs"):
            make_settings(**{**opened, **missing})
    with pytest.raises(ValidationError, match="must use https"):
        make_settings(**{**opened, "app_base_url": "http://127.0.0.1"})


def test_nothing_in_the_repository_opens_sign_in() -> None:
    for name in (
        ".env.example",
        "docker-compose.yml",
        "backend/docker-compose.test.yml",
        "backend/Dockerfile",
        ".github/workflows/ci.yml",
    ):
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        for line in text.splitlines():
            if "PUBLIC_SIGN_IN_ENABLED" in line and not line.lstrip().startswith("#"):
                assert line.strip() in (
                    "PUBLIC_SIGN_IN_ENABLED=false",
                    "PUBLIC_SIGN_IN_ENABLED:",
                ), name


@pytest.mark.parametrize(
    "value",
    ["caddy", "172.30.241.0/29", "1.2.3.4,5.6.7.8", "*", "224.0.0.1", "::", "1"],
)
def test_the_proxy_is_one_address(make_settings: SettingsFactory, value: str) -> None:
    with pytest.raises(ValidationError, match="trusted_proxy_ip"):
        make_settings(trusted_proxy_ip=value)


def test_no_proxy_is_none(make_settings: SettingsFactory) -> None:
    assert make_settings(trusted_proxy_ip=" ").trusted_proxy_ip is None


def test_both_routes_pass_the_gate_and_set_httponly() -> None:
    tree = ast.parse(Path(auth_routes.__file__).read_text(encoding="utf-8"))
    handlers = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)]

    assert [handler.name for handler in handlers] == [
        "github_login",
        "github_callback",
        "logout",
    ]
    # The dependency that answers 404 (or 503) runs before each handler.
    gates = ["get_login_service", "get_login_service", "get_session_service"]
    for handler, gate in zip(handlers, gates, strict=True):
        assert f"Depends({gate})" in ast.unparse(handler.args)
    source = ast.unparse(tree)
    # Two cookies, each set once and removed once. Every one of the four
    # calls is HttpOnly; none switches it off.
    assert source.count("set_cookie(") == 2
    assert source.count("delete_cookie(") == 2
    assert source.count("httponly=True") == 4
    assert "httponly=False" not in source
    assert source.count("samesite='lax'") == 4
    # Secure always comes from the settings, never from a literal.
    assert "secure=False" not in source
    assert "secure=True" not in source
    assert source.count("secure=cookie.secure") == 2
    assert source.count("secure=session_cookie.secure") == 2


async def test_missing_service_inside_the_gate_answers_503(
    make_settings: SettingsFactory,
) -> None:
    class Request:
        class app:  # noqa: N801
            class state:  # noqa: N801
                settings = make_settings()
                login_service = None

    with pytest.raises(ServiceUnavailableError, match="not configured"):
        deps.get_login_service(Request())  # type: ignore[arg-type]

    # Configured and local: the route receives the service built at startup.
    built = object()
    Request.app.state.login_service = built  # type: ignore[assignment]
    assert deps.get_login_service(Request()) is built  # type: ignore[arg-type]


def test_gate_comes_before_the_service_is_even_looked_up() -> None:
    source = ast.unparse(
        next(
            node
            for node in ast.parse(Path(deps.__file__).read_text(encoding="utf-8")).body
            if isinstance(node, ast.FunctionDef) and node.name == "get_login_service"
        )
    )

    assert source.index("sign_in_allowed_here") < source.index("getattr(")
    assert source.index("raise NotFoundError") < source.index("getattr(")
    assert "NotFoundError" in source


# --- Wiring ----------------------------------------------------------------------


async def test_app_builds_the_service_only_when_configured(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    plain = create_app(make_settings())
    async with plain.router.lifespan_context(plain):
        assert plain.state.login_service is None

    configured = create_app(
        make_settings(
            github_app_client_id=CLIENT_ID,
            github_app_private_key_path=app_key_file,
            github_app_client_secret=DUMMY_CLIENT_SECRET,
            token_encryption_keys=DUMMY_KEY,
        )
    )
    buffer = io.StringIO()
    async with configured.router.lifespan_context(configured):
        configure_logging("INFO", "json", stream=buffer)
        assert isinstance(configured.state.login_service, GitHubLoginService)
    assert DUMMY_CLIENT_SECRET not in buffer.getvalue()


def test_service_is_built_from_settings_alone(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    settings = make_settings(
        github_app_client_id=CLIENT_ID,
        github_app_private_key_path=app_key_file,
        github_app_client_secret=DUMMY_CLIENT_SECRET,
        token_encryption_keys=DUMMY_KEY,
        admin_github_ids="31337",
    )

    # Neither the Redis client nor the session factory connects here.
    sessions = async_sessionmaker[AsyncSession]()
    service = build_login_service(settings, Redis(), sessions)

    assert service is not None
    assert service._callback_url == "http://127.0.0.1:5174/auth/github/callback"
    assert service._base_url == "http://127.0.0.1:5174"
    # What is written down after a sign-in is the real thing, not a stand-in.
    assert isinstance(service._complete, LoginRecorder)
    assert service._complete._max_age == timedelta(hours=settings.session_max_age_hours)
    # They get in while nobody new does.
    assert service._complete._admins == settings.admin_ids() == {31337}
    assert build_login_service(make_settings(), Redis(), sessions) is None
    for text in (repr(vars(service)), repr(vars(service._complete))):
        assert DUMMY_CLIENT_SECRET not in text
        assert DUMMY_KEY not in text


@pytest.mark.parametrize(
    "missing",
    ["github_app_client_secret", "token_encryption_keys"],
)
def test_no_service_without_secret_or_encryption_key(
    make_settings: SettingsFactory, app_key_file: Path, missing: str
) -> None:
    complete = {
        "github_app_client_id": CLIENT_ID,
        "github_app_private_key_path": app_key_file,
        "github_app_client_secret": DUMMY_CLIENT_SECRET,
        "token_encryption_keys": DUMMY_KEY,
    }
    del complete[missing]
    settings = make_settings(**complete)

    # Without a key the tokens could not be stored safely, so nobody signs in.
    assert settings.github_sign_in_configured is False
    assert (
        build_login_service(settings, Redis(), async_sessionmaker[AsyncSession]())
        is None
    )


def test_routes_are_registered_without_a_version_prefix(
    make_settings: SettingsFactory,
) -> None:
    paths = set(create_app(make_settings(app_env="local")).openapi()["paths"])

    # The callback URL is registered at GitHub and must not move.
    assert {"/auth/github/login", "/auth/github/callback"} <= paths


def test_check_command_prints_the_callback_url_and_no_secret(
    make_settings: SettingsFactory,
    app_key_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    check._print_sign_in(
        make_settings(
            github_app_client_id=CLIENT_ID,
            github_app_private_key_path=app_key_file,
            github_app_client_secret=DUMMY_CLIENT_SECRET,
            token_encryption_keys=DUMMY_KEY,
        )
    )
    check._print_sign_in(make_settings(app_base_url="https://codesage.example"))

    printed = capsys.readouterr().out
    assert "client id, client secret and encryption key are set" in printed
    assert "http://127.0.0.1:5174/auth/github/callback" in printed
    assert "not configured" in printed
    assert "TOKEN_ENCRYPTION_KEYS: MISSING" in printed
    assert "local-only for now" in printed
    assert DUMMY_CLIENT_SECRET not in printed
    assert DUMMY_KEY not in printed


def test_check_command_reminds_of_a_rotation_in_progress(
    make_settings: SettingsFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    check._print_sign_in(
        make_settings(token_encryption_keys=f"{DUMMY_KEY},{DUMMY_OLD_KEY}")
    )

    printed = capsys.readouterr().out
    # How many keys, and what to do. Never a key.
    assert "2 encryption keys are configured" in printed
    assert "rotate-encryption-keys" in printed
    assert DUMMY_KEY not in printed
    assert DUMMY_OLD_KEY not in printed


# --- Guards ----------------------------------------------------------------------


def test_building_blocks_know_neither_github_nor_the_database() -> None:
    for path in sorted((SOURCE_DIR / "auth").glob("*.py")):
        imported = _imports(path)
        own = {name for name in imported if name.startswith("app.")}

        # Only each other, and the small Redis helper.
        assert own <= {
            "app.auth.pkce",
            "app.auth.session_tokens",
            "app.core.redis_client",
        }, path.name
        assert not {n.split(".")[0] for n in imported} & {
            "githubkit",
            "sqlalchemy",
            "fastapi",
            "httpx",
        }, path.name


def test_routes_touch_neither_redis_nor_github_directly() -> None:
    imported = _imports(SOURCE_DIR / "api" / "routes" / "auth.py")

    assert not {n.split(".")[0] for n in imported} & {"redis", "githubkit", "httpx"}
    assert "app.github.oauth" not in imported
    assert "app.auth.pkce" not in imported


def test_the_github_half_of_a_sign_in_does_not_know_the_database() -> None:
    # Confirming who signs in (these modules) and writing it down
    # (app.services.accounts) are two steps. The first one talks to GitHub
    # and Redis only.
    for relative in SIGN_IN_MODULES:
        imported = _imports(SOURCE_DIR / relative)

        assert not {n for n in imported if n.startswith("sqlalchemy")}, relative
        assert "app.models" not in imported, relative
        assert not {n for n in imported if n.startswith("app.repositories")}, relative


_SECRET_NAMES = (
    "code",
    "state",
    "nonce",
    "verifier",
    "challenge",
    "token",
    "secret",
    "cookie",
    "login",
    "name",
    "avatar",
)


def test_no_log_call_is_handed_a_secret_or_profile_data() -> None:
    checked = 0
    for relative in SIGN_IN_MODULES:
        tree = ast.parse((SOURCE_DIR / relative).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            called = ast.unparse(node.func)
            # `log.info(...)` and friends, and `level(...)`, which is
            # `log.error` or `log.warning` picked at run time.
            if not (called.startswith("log.") or called == "level"):
                continue
            checked += 1
            for keyword in node.keywords:
                where = f"{relative}:{node.lineno}"
                if keyword.arg is None:
                    # `**fields`: built by the service from fixed words.
                    assert ast.unparse(keyword.value) == "fields", where
                    continue
                assert keyword.arg in {
                    "step",
                    "error_type",
                    "next_is_default",
                    "github_user_id",
                    "outcome",
                }, where
                # No value is read from a variable with a telling name.
                for name in ast.walk(keyword.value):
                    if isinstance(name, ast.Name | ast.Attribute):
                        text = ast.unparse(name).lower()
                        assert not any(
                            part in text.replace("github_user_id", "")
                            for part in _SECRET_NAMES
                            if part not in ("name", "login")
                        ), where

    # The service logs; the building blocks and the routes do not.
    assert checked == 4


def test_fields_logged_on_failure_are_fixed_words_only() -> None:
    source = (SOURCE_DIR / "services" / "login.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    keys: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            keys.update(
                key.value
                for key in node.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            )
        if isinstance(node, ast.Subscript) and ast.unparse(node.value) == "fields":
            keys.add(ast.literal_eval(node.slice))

    assert keys == {"step", "reason", "configuration_problem", "error_type"}
    # No exception text is ever logged or put into a redirect.
    assert "str(exc)" not in source
    assert "repr(exc)" not in source
    assert "exc.args" not in source


def test_only_the_state_store_talks_to_redis_about_sign_in() -> None:
    users = [
        relative
        for relative in SIGN_IN_MODULES
        if "self._redis" in (SOURCE_DIR / relative).read_text(encoding="utf-8")
    ]

    assert users == ["auth/state_store.py"]
    source = (SOURCE_DIR / "auth" / "state_store.py").read_text(encoding="utf-8")
    # Read-and-delete in one step, an expiry on every write.
    assert "self._redis.getdel(" in source
    assert "self._redis.get(" not in source
    assert "ex=int(STATE_TTL.total_seconds())" in source
    assert "nx=True" in source
    assert "hmac.compare_digest(" in source


def test_random_values_come_from_the_secrets_module() -> None:
    for relative in ("auth/state_store.py", "auth/pkce.py"):
        imported = _imports(SOURCE_DIR / relative)

        assert "secrets" in imported
        assert "random" not in imported
        assert "uuid" not in imported


def test_env_example_documents_the_two_settings() -> None:
    lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()

    # The secret is empty in the example; the address is the local default.
    assert "GITHUB_APP_CLIENT_SECRET=" in lines
    assert "APP_BASE_URL=http://127.0.0.1:5174" in lines
    text = "\n".join(lines)
    assert "/auth/github/callback" in text
    assert "local-only" in text


def test_dev_server_passes_sign_in_and_api_paths_to_the_api() -> None:
    source = VITE_CONFIG.read_text(encoding="utf-8")

    assert "const API_ORIGIN = 'http://127.0.0.1:8100'" in source
    assert "const API_PATHS = ['/api', '/auth']" in source
    # The API must see the Host the browser used.
    assert "changeOrigin: false" in source
    assert source.count("proxy: apiProxy") == 2
    # The webhook endpoint is for GitHub, not for the browser.
    assert "/webhooks" not in source
