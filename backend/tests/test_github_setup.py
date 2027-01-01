"""GitHub App settings, startup wiring, the manual check and layer guards."""

import ast
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
import uvicorn
from fastapi import FastAPI
from pydantic import ValidationError

import app.__main__ as entry_point
from app.api.deps import get_github_app_auth
from app.core.config import Settings
from app.core.errors import ServiceUnavailableError
from app.github import check
from app.github.app_auth import GitHubAppAuth, build_github_app_auth
from app.github.errors import GitHubAppKeyError
from app.main import create_app
from support.github import API, CLIENT_ID, DUMMY_TOKEN, sent_jwt

SettingsFactory = Callable[..., Settings]

BACKEND_DIR = Path(__file__).resolve().parents[1]
SOURCE_DIR = BACKEND_DIR / "src" / "app"
ENV_EXAMPLE = BACKEND_DIR.parent / ".env.example"


# --- Settings ------------------------------------------------------------------


def test_github_app_is_optional_outside_production(
    make_settings: SettingsFactory,
) -> None:
    settings = make_settings()

    assert settings.github_app_client_id is None
    assert settings.github_app_private_key_path is None
    assert settings.github_app_configured is False


def test_github_app_settings_are_read(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    settings = make_settings(
        github_app_client_id=CLIENT_ID, github_app_private_key_path=str(app_key_file)
    )

    assert settings.github_app_configured is True
    assert settings.github_app_private_key_path == app_key_file


def test_empty_values_in_env_mean_not_configured(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `.env.example` ships both names with an empty value.
    monkeypatch.setenv("GITHUB_APP_CLIENT_ID", "")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY_PATH", "   ")

    settings = make_settings()

    assert settings.github_app_configured is False
    assert settings.github_app_private_key_path is None


def test_one_setting_without_the_other_is_rejected(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    with pytest.raises(ValidationError, match="must be set together"):
        make_settings(github_app_client_id=CLIENT_ID)
    with pytest.raises(ValidationError, match="must be set together"):
        make_settings(github_app_private_key_path=app_key_file)


def test_relative_key_path_is_rejected(make_settings: SettingsFactory) -> None:
    with pytest.raises(ValidationError, match="must be an absolute path"):
        make_settings(
            github_app_client_id=CLIENT_ID, github_app_private_key_path="keys/app.pem"
        )


@pytest.mark.parametrize("client_id", ["has space", "x" * 65, "semi;colon"])
def test_malformed_client_id_is_rejected(
    make_settings: SettingsFactory, app_key_file: Path, client_id: str
) -> None:
    with pytest.raises(ValidationError, match="may only contain"):
        make_settings(
            github_app_client_id=client_id, github_app_private_key_path=app_key_file
        )


@pytest.mark.parametrize("slug", ["codesage", "Code-Sage-2", "x" * 100])
def test_the_name_of_the_app_in_its_address(
    make_settings: SettingsFactory, slug: str
) -> None:
    # Alone: the link does not need the key.
    assert make_settings(github_app_slug=slug).github_app_slug == slug


@pytest.mark.parametrize(
    "slug",
    ["a/b", "../x", "a b", "a?b", "a#b", "a.b", "-a", "a-", "a--b", "a\n", "x" * 101],
)
def test_what_could_change_the_address_is_rejected(
    make_settings: SettingsFactory, slug: str
) -> None:
    with pytest.raises(ValidationError, match="may only contain letters"):
        make_settings(github_app_slug=slug)


def test_no_name_is_no_link(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert make_settings().github_app_slug is None
    monkeypatch.setenv("GITHUB_APP_SLUG", " ")
    assert make_settings().github_app_slug is None


def test_production_requires_the_github_app(make_settings: SettingsFactory) -> None:
    with pytest.raises(ValidationError, match="required in production"):
        make_settings(app_env="production")


def test_no_setting_can_hold_the_key_itself() -> None:
    # Only the PATH of the key file is a setting. A key in an environment
    # variable would show up in `docker inspect`, crash dumps and CI logs.
    github_fields = {name for name in Settings.model_fields if "github" in name}

    # The webhook secret and the client secret are a different thing:
    # shared secrets that must exist as a value on both sides. The private
    # KEY has no field.
    assert github_fields == {
        # Numeric ids of GitHub accounts. Public numbers, not a key.
        "admin_github_ids",
        "github_app_client_id",
        "github_app_client_secret",
        "github_app_private_key_path",
        # The name in the address of its page. Public.
        "github_app_slug",
        "github_webhook_secret",
    }
    assert not [name for name in Settings.model_fields if "private_key" in name][1:]


def test_env_example_documents_both_settings_empty() -> None:
    lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()

    assert "GITHUB_APP_CLIENT_ID=" in lines
    assert "GITHUB_APP_PRIVATE_KEY_PATH=" in lines


# --- Startup wiring ------------------------------------------------------------


async def test_app_starts_without_the_github_app(app: FastAPI) -> None:
    async with app.router.lifespan_context(app):
        assert app.state.github_app_auth is None


async def test_app_builds_the_auth_service_when_configured(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    app = create_app(
        make_settings(
            github_app_client_id=CLIENT_ID, github_app_private_key_path=app_key_file
        )
    )

    async with app.router.lifespan_context(app):
        assert isinstance(app.state.github_app_auth, GitHubAppAuth)


async def test_startup_fails_on_a_bad_key_and_names_only_the_setting(
    make_settings: SettingsFactory, tmp_path: Path
) -> None:
    bad = tmp_path / "bad.pem"
    bad.write_bytes(b"not a key")
    app = create_app(
        make_settings(github_app_client_id=CLIENT_ID, github_app_private_key_path=bad)
    )

    with pytest.raises(GitHubAppKeyError) as caught:
        async with app.router.lifespan_context(app):
            pytest.fail("the app must not start")

    assert "GITHUB_APP_PRIVATE_KEY_PATH" in str(caught.value)
    assert str(tmp_path) not in str(caught.value)


def test_build_returns_none_when_not_configured(
    make_settings: SettingsFactory,
) -> None:
    assert build_github_app_auth(make_settings(), redis=None) is None  # type: ignore[arg-type]


async def test_dependency_refuses_when_the_app_is_not_configured(
    app: FastAPI,
) -> None:
    class _Request:
        def __init__(self, application: FastAPI) -> None:
            self.app = application

    async with app.router.lifespan_context(app):
        with pytest.raises(ServiceUnavailableError, match="not configured"):
            get_github_app_auth(_Request(app))  # type: ignore[arg-type]

        marker = object()
        app.state.github_app_auth = marker
        assert get_github_app_auth(_Request(app)) is marker  # type: ignore[arg-type]


async def test_no_route_exposes_github_credentials(app: FastAPI) -> None:
    paths = {getattr(route, "path", "") for route in app.routes}

    assert not [path for path in paths if "token" in path or "github" in path]


# --- `python -m app` -----------------------------------------------------------


def test_entry_point_stops_on_a_bad_key_before_starting_the_server(
    make_settings: SettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing.pem"
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: pytest.fail("must not start"))
    monkeypatch.setattr(
        entry_point,
        "get_settings",
        lambda: make_settings(
            github_app_client_id=CLIENT_ID, github_app_private_key_path=missing
        ),
    )

    with pytest.raises(SystemExit) as caught:
        entry_point.main()

    assert caught.value.code == 1
    error = capsys.readouterr().err
    assert "GITHUB_APP_PRIVATE_KEY_PATH" in error
    assert "does not exist" in error
    assert str(tmp_path) not in error
    assert "Traceback" not in error


def test_entry_point_starts_with_a_good_key(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch, app_key_file: Path
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(uvicorn, "run", lambda target, **kw: calls.append(kw))
    monkeypatch.setattr(
        entry_point,
        "get_settings",
        lambda: make_settings(
            github_app_client_id=CLIENT_ID, github_app_private_key_path=app_key_file
        ),
    )

    entry_point.main()

    assert len(calls) == 1


# --- The manual check command --------------------------------------------------


class _MemoryRedis:
    """The few Redis commands the cache uses, in memory. For the check only;
    the cache itself is tested against the real test Redis."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.closed = False

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int) -> bool:
        assert ex > 0
        self.data[key] = value
        return True

    async def delete(self, *keys: str) -> int:
        return sum(1 for key in keys if self.data.pop(key, None) is not None)

    async def incr(self, key: str) -> int:
        self.data[key] = str(int(self.data.get(key, "0")) + 1)
        return int(self.data[key])

    async def expire(self, key: str, seconds: int) -> bool:
        assert seconds > 0
        return key in self.data

    async def eval(self, script: str, numkeys: int, *arguments: str) -> int:
        # What the cache's script does: store only if the epoch is unchanged.
        epoch_key, key, epoch, value, seconds = arguments
        assert numkeys == 2
        assert int(seconds) > 0
        if self.data.get(epoch_key, "0") != epoch:
            return 0
        self.data[key] = value
        return 1

    async def scan_iter(self, match: str, count: int) -> Any:
        prefix = match.removesuffix("*")
        for key in [key for key in self.data if key.startswith(prefix)]:
            yield key

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def check_redis(monkeypatch: pytest.MonkeyPatch) -> _MemoryRedis:
    redis = _MemoryRedis()
    monkeypatch.setattr(check, "create_redis", lambda settings: redis)
    return redis


def _mock_app(router: respx.MockRouter, installations: list[dict[str, Any]]) -> None:
    router.get(f"{API}/app").mock(
        return_value=httpx.Response(
            200,
            json={
                "slug": "codesage-dev",
                "name": "CodeSage Dev",
                "permissions": {"metadata": "read"},
            },
        )
    )
    router.get(f"{API}/app/installations").mock(
        return_value=httpx.Response(200, json=installations)
    )


async def test_check_prints_facts_and_no_credential(
    make_settings: SettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    http_mock: respx.MockRouter,
    check_redis: _MemoryRedis,
    app_key_file: Path,
) -> None:
    settings = make_settings(
        github_app_client_id=CLIENT_ID, github_app_private_key_path=app_key_file
    )
    monkeypatch.setattr(check, "get_settings", lambda: settings)
    installation = {
        "id": 42,
        "account": {"login": "someone"},
        "repository_selection": "selected",
    }
    _mock_app(http_mock, [installation])
    # Expiry relative to the real clock, because the check uses the real one.
    token_route = http_mock.post(f"{API}/app/installations/42/access_tokens").mock(
        return_value=httpx.Response(
            201, json={"token": DUMMY_TOKEN, "expires_at": "2999-01-01T00:00:00Z"}
        )
    )

    exit_code = await check.run()

    output = capsys.readouterr()
    printed = output.out + output.err
    assert exit_code == 0
    assert "App: CodeSage Dev" in printed
    assert "metadata:read" in printed
    assert "id 42, account someone, repositories: selected" in printed
    assert "Value: [hidden]" in printed
    assert "served from the Redis cache: True" in printed
    # One request to GitHub for two token calls: the second was a cache hit.
    assert token_route.call_count == 1
    assert DUMMY_TOKEN not in printed
    assert sent_jwt(token_route.calls.last.request) not in printed
    assert "eyJ" not in printed
    assert str(app_key_file) not in printed
    assert check_redis.closed is True


async def test_check_explains_what_to_do_when_not_configured(
    make_settings: SettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    check_redis: _MemoryRedis,
) -> None:
    monkeypatch.setattr(check, "get_settings", lambda: make_settings())

    assert await check.run() == 2

    assert "GITHUB_APP_CLIENT_ID" in capsys.readouterr().out
    assert check_redis.closed is True


async def test_check_reports_no_installation(
    make_settings: SettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    http_mock: respx.MockRouter,
    check_redis: _MemoryRedis,
    app_key_file: Path,
) -> None:
    settings = make_settings(
        github_app_client_id=CLIENT_ID, github_app_private_key_path=app_key_file
    )
    monkeypatch.setattr(check, "get_settings", lambda: settings)
    _mock_app(http_mock, [])

    assert await check.run() == 3

    assert "Install the App on a repository" in capsys.readouterr().out


async def test_check_reports_a_rejected_jwt_without_details(
    make_settings: SettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    http_mock: respx.MockRouter,
    check_redis: _MemoryRedis,
    app_key_file: Path,
) -> None:
    settings = make_settings(
        github_app_client_id=CLIENT_ID, github_app_private_key_path=app_key_file
    )
    monkeypatch.setattr(check, "get_settings", lambda: settings)
    http_mock.get(f"{API}/app").mock(
        return_value=httpx.Response(401, json={"message": "secret detail from GitHub"})
    )

    assert await check.run() == 1

    printed = capsys.readouterr().out
    assert "Failed: GitHub rejected the App JWT" in printed
    assert "secret detail" not in printed
    assert "Traceback" not in printed


async def test_check_reports_invalid_settings_without_values(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("POSTGRES_PASSWORD", "short-recognisable-value")
    monkeypatch.setenv("REDIS_PASSWORD", "r" * 32)

    assert await check.run() == 1

    printed = capsys.readouterr().out
    assert "Invalid configuration:" in printed
    assert "postgres_password" in printed
    assert "short-recognisable-value" not in printed


def test_check_main_exits_with_the_result(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_run() -> int:
        return 3

    monkeypatch.setattr(check, "run", fake_run)

    with pytest.raises(SystemExit) as caught:
        check.main()

    assert caught.value.code == 3


# --- Layer guards --------------------------------------------------------------


def _imports(path: Path) -> set[str]:
    """The top-level names of every module a file imports."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    return names


def test_only_the_github_package_imports_githubkit_and_jwt() -> None:
    offenders = [
        path.relative_to(SOURCE_DIR).as_posix()
        for path in SOURCE_DIR.rglob("*.py")
        if "github" not in path.relative_to(SOURCE_DIR).parts
        and _imports(path) & {"githubkit", "jwt"}
    ]

    assert offenders == []


def test_only_six_modules_talk_http_to_github() -> None:
    users = sorted(
        path.name
        for path in (SOURCE_DIR / "github").glob("*.py")
        if "githubkit" in _imports(path)
    )

    # client.py acts as the App, comments.py posts one comment with an
    # installation token, oauth.py signs a user in and refreshes their
    # tokens, user_api.py asks what a user may see, pulls.py reads a pull request,
    # reviews.py publishes the review.
    assert users == [
        "client.py",
        "comments.py",
        "oauth.py",
        "pulls.py",
        "reviews.py",
        "user_api.py",
    ]


def test_only_the_key_module_reads_key_files_or_signs() -> None:
    users = sorted(
        path.name for path in SOURCE_DIR.rglob("*.py") if _imports(path) & {"jwt"}
    )

    assert users == ["app_key.py"]


def test_only_two_modules_use_the_cryptography_library() -> None:
    users = sorted(
        path.name
        for path in SOURCE_DIR.rglob("*.py")
        if any(name.split(".")[0] == "cryptography" for name in _imports(path))
    )

    # The App's private key, and the cipher for stored user tokens.
    assert users == ["app_key.py", "token_cipher.py"]
