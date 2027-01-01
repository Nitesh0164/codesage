"""Every process has ONE memory of GitHub's limits, and every client uses it."""

import ast
import importlib
import inspect
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
import respx
from pydantic import SecretStr

from app.core.config import Settings
from app.github.client import GitHubAppClient
from app.github.comments import GitHubComments
from app.github.errors import GitHubUnavailableError
from app.github.oauth import GitHubOAuthClient
from app.github.pulls import GitHubPulls
from app.github.rate_limit import RateLimits
from app.github.reviews import GitHubReviews
from app.github.user_api import GitHubUserClient, RequestBudget
from app.jobs import review_worker, sandbox_worker, worker
from app.main import create_app
from app.services.test_writing import AiTestWriter
from support.github import API, CLIENT_ID, DUMMY_TOKEN
from support.keys import DUMMY_KEY
from support.oauth import DUMMY_CLIENT_SECRET

SettingsFactory = Callable[..., Settings]
SOURCE = Path(inspect.getfile(create_app)).parent
# It asks before there is a user, see its docstring.
WITHOUT = {GitHubOAuthClient.__name__}
# Commands that end after a few requests.
COMMANDS = {"cli/access_check.py", "github/check.py"}


class NoRedis:
    """Counts nothing, answers nothing: no test here needs a real one."""

    def __init__(self) -> None:
        self.entries: dict[str, int] = {}

    async def ttl(self, key: str) -> int:
        return self.entries.get(key, -2)

    async def set(self, key: str, value: str, *, ex: int, nx: bool) -> bool:
        self.entries[key] = ex
        return True


@pytest.fixture
def settings(make_settings: SettingsFactory, app_key_file: Path) -> Settings:
    return make_settings(
        github_app_client_id=CLIENT_ID,
        github_app_private_key_path=app_key_file,
        github_app_client_secret=DUMMY_CLIENT_SECRET,
        token_encryption_keys=DUMMY_KEY,
    )


def _everything_in(value: Any, seen: set[int]) -> Iterator[Any]:
    """``value`` and whatever of ours hangs on it."""
    if id(value) in seen:
        return
    seen.add(id(value))
    inner: list[Any] = []
    if isinstance(value, dict):
        inner = list(value.values())
    elif isinstance(value, list | tuple | set | frozenset):
        inner = list(value)
    elif type(value).__module__.startswith("app."):
        yield value
        names = [*getattr(value, "__dict__", {}), *getattr(value, "__slots__", ())]
        inner = [getattr(value, name, None) for name in names]
    for one in inner:
        yield from _everything_in(one, seen)


@asynccontextmanager
async def _api(settings: Settings) -> AsyncIterator[Any]:
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        yield app.state._state


@asynccontextmanager
async def _worker(module: Any, settings: Settings) -> AsyncIterator[Any]:
    ctx: dict[str, Any] = {"settings": settings, "redis": NoRedis()}
    await module.startup(ctx)
    try:
        yield ctx
    finally:
        await module.shutdown(ctx)


PROCESSES: dict[str, tuple[Callable[[Settings], Any], set[type]]] = {
    "api": (_api, {GitHubAppClient, GitHubUserClient}),
    "worker": (
        lambda settings: _worker(worker, settings),
        {GitHubAppClient, GitHubUserClient, GitHubComments},
    ),
    "review_worker": (
        lambda settings: _worker(review_worker, settings),
        {GitHubAppClient, GitHubPulls, GitHubReviews},
    ),
    "sandbox_worker": (
        lambda settings: _worker(sandbox_worker, settings),
        {GitHubAppClient, GitHubPulls},
    ),
}


@pytest.mark.parametrize("name", PROCESSES)
async def test_all_clients_of_a_process_share_one_memory(
    settings: Settings, name: str
) -> None:
    start, expected = PROCESSES[name]
    async with start(settings) as made:
        clients = [
            one
            for one in _everything_in(made, set())
            if type(one).__module__.startswith("app.github.")
            and isinstance(getattr(one, "_limits", None), RateLimits)
        ]
        assert {type(one) for one in clients} == expected
        (shared,) = {id(one._limits): one._limits for one in clients}.values()
        redis = made["redis"]
        assert shared._redis is redis


@pytest.mark.parametrize("switched_on", [None, False, True])
async def test_tests_are_written_only_if_switched_on(
    settings: Settings, switched_on: bool | None
) -> None:
    """It costs money, so it is off unless somebody says otherwise."""
    if switched_on is not None:
        settings = settings.model_copy(update={"review_generate_tests": switched_on})
    async with _worker(review_worker, settings) as made:
        writers = [
            one for one in _everything_in(made, set()) if isinstance(one, AiTestWriter)
        ]
        assert len(writers) == (1 if switched_on else 0)


def _clients() -> set[str]:
    """Every class of the package that talks to GitHub."""
    found = set()
    for path in (SOURCE / "github").glob("*.py"):
        if "githubkit" not in path.read_text(encoding="utf-8"):
            continue
        module = importlib.import_module(f"app.github.{path.stem}")
        for name, one in vars(module).items():
            if inspect.isclass(one) and one.__module__ == module.__name__:
                source = inspect.getsource(one)
                if "GitHub(" in source and not name.startswith("_"):
                    found.add(name)
    return found


def test_every_client_can_be_given_the_memory() -> None:
    clients = _clients()
    assert {one.__name__ for _, made in PROCESSES.values() for one in made} | (
        WITHOUT
    ) == clients


def test_nowhere_is_a_client_made_without_it() -> None:
    needs = _clients() - WITHOUT
    needs |= {"build_github_app_auth", "build_access_sync", "build_live_admin_verifier"}
    seen, forgotten = set(), []
    for path in SOURCE.rglob("*.py"):
        where = path.relative_to(SOURCE).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = ast.unparse(node.func).rpartition(".")[2]
            if name not in needs:
                continue
            seen.add(name)
            given = {one.arg: ast.unparse(one.value) for one in node.keywords}
            if given.get("limits", "None") == "None" and where not in COMMANDS:
                forgotten.append(f"{where}: {name}")
    assert forgotten == []
    assert seen == needs


async def test_a_limit_one_process_meets_is_respected_by_another(
    settings: Settings, http_mock: respx.MockRouter
) -> None:
    """Both as they are really started, with the same Redis."""
    url = f"{API}/user/installations/42/repositories"
    route = http_mock.get(url).respond(429, headers={"retry-after": "60"})
    redis = NoRedis()
    made: Any = redis
    first: dict[str, Any] = {"settings": settings, "redis": made}
    second: dict[str, Any] = {"settings": settings, "redis": made}
    asked: list[GitHubUserClient] = []
    for ctx in (first, second):
        await worker.startup(ctx)
        found = [
            one
            for one in _everything_in(ctx, set())
            if isinstance(one, GitHubUserClient)
        ]
        asked += found[:1]
        await worker.shutdown(ctx)
    assert len(asked) == 2
    for client in asked:
        with pytest.raises(GitHubUnavailableError, match="rate limited") as caught:
            await client.list_installation_repositories(
                SecretStr(DUMMY_TOKEN), 42, RequestBudget(5, 60)
            )
        assert caught.value.retry_after_seconds == 60
    assert route.call_count == 1
