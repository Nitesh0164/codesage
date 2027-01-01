"""Phase 2.4 set-up: the admin setting, and rules about the code itself.

The second half reads the source instead of running it. Each of those tests
turns a sentence from CLAUDE.md into something that fails when a later
change forgets it.
"""

import ast
import inspect
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.routing import APIRoute
from pydantic import ValidationError

from app.api.deps import get_admin, get_current_user, get_optional_user
from app.api.routes import admin as admin_routes
from app.api.routes import repos as repo_routes
from app.core.config import MAX_ADMIN_GITHUB_IDS, Settings
from app.main import create_app
from app.models.audit_log import ACTION_PATTERN
from app.repositories import admin as admin_queries
from app.repositories import admin_changes, admin_reads, audit_log, tenant
from app.repositories.context import (
    SystemContext,
    UserContext,
    issue_admin_context,
)

SettingsFactory = Callable[..., Settings]

BACKEND_DIR = Path(__file__).resolve().parents[1]
SOURCE_DIR = BACKEND_DIR / "src" / "app"
REPO_ROOT = BACKEND_DIR.parent
NOW = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)


def _source(relative: str) -> str:
    return (SOURCE_DIR / relative).read_text(encoding="utf-8")


def _tree(relative: str) -> ast.Module:
    return ast.parse(_source(relative))


def _function(relative: str, name: str) -> str:
    for node in ast.walk(_tree(relative)):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and (
            node.name == name
        ):
            return ast.unparse(node)
    raise AssertionError(f"{name} not found in {relative}")


def _files() -> list[tuple[str, str]]:
    return sorted(
        (path.relative_to(SOURCE_DIR).as_posix(), path.read_text(encoding="utf-8"))
        for path in SOURCE_DIR.rglob("*.py")
    )


def _files_with(needle: str) -> list[str]:
    return [relative for relative, source in _files() if needle in source]


def _calls(relative: str, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(_tree(relative))
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == name)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == name)
        )
    ]


# --- ADMIN_GITHUB_IDS -----------------------------------------------------------


def test_nobody_is_an_admin_by_default(make_settings: SettingsFactory) -> None:
    settings = make_settings()

    assert settings.admin_github_ids == ""
    assert settings.admin_ids() == frozenset()


@pytest.mark.parametrize(
    ("value", "ids"),
    [
        ("31337", {31337}),
        ("31337,42424", {31337, 42424}),
        (" 31337 , 42424 ", {31337, 42424}),
        ("1", {1}),
        (str(2**63 - 1), {2**63 - 1}),
        ("", set()),
        ("   ", set()),
    ],
)
def test_admin_ids_are_read_from_a_comma_separated_list(
    make_settings: SettingsFactory, value: str, ids: set[int]
) -> None:
    settings = make_settings(admin_github_ids=value)

    assert settings.admin_ids() == frozenset(ids)
    assert all(type(item) is int for item in settings.admin_ids())
    # Stored without the spaces.
    assert " " not in settings.admin_github_ids


@pytest.mark.parametrize(
    "value",
    [
        "octocat",
        "31337,octocat",
        "@31337",
        "31337,,42424",
        "31337,",
        ",31337",
        ",",
        "-1",
        "+1",
        "0",
        "007",
        "1.5",
        "1e3",
        "0x10",
        "3 1337",
        "31337;42424",
        "31337 42424",
        "[31337]",
        '["31337"]',
        "true",
        "*",
        "٣١٣٣٧",
        str(2**63),
        "9" * 30,
        "31337,31337",
        "31337, 31337",
    ],
)
def test_anything_that_is_not_a_list_of_github_ids_is_refused_at_startup(
    make_settings: SettingsFactory, value: str
) -> None:
    # A typo here must stop the application, not make somebody an admin
    # (or silently make nobody one).
    with pytest.raises(ValidationError, match="admin_github_ids"):
        make_settings(admin_github_ids=value)


def test_a_long_list_of_admins_is_refused(make_settings: SettingsFactory) -> None:
    allowed = ",".join(str(n) for n in range(1, MAX_ADMIN_GITHUB_IDS + 1))
    too_many = ",".join(str(n) for n in range(1, MAX_ADMIN_GITHUB_IDS + 2))

    assert len(make_settings(admin_github_ids=allowed).admin_ids()) == 20
    with pytest.raises(ValidationError, match="at most 20"):
        make_settings(admin_github_ids=too_many)


def test_the_setting_is_read_from_the_environment_as_plain_text(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Not as JSON: `ADMIN_GITHUB_IDS=31337,42424` is what .env holds.
    monkeypatch.setenv("ADMIN_GITHUB_IDS", "31337,42424")

    assert make_settings().admin_ids() == frozenset({31337, 42424})


def test_the_example_file_documents_the_setting_and_names_nobody() -> None:
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")

    (line,) = [
        line for line in example.splitlines() if line.startswith("ADMIN_GITHUB_IDS")
    ]
    assert line == "ADMIN_GITHUB_IDS="


def test_admin_ids_are_the_only_admin_setting() -> None:
    names = {name for name in Settings.model_fields if "admin" in name}

    assert names == {"admin_github_ids"}


async def test_startup_logs_how_many_admins_not_who(
    make_settings: SettingsFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    app = create_app(make_settings(admin_github_ids="31337,42424", log_format="json"))

    async with app.router.lifespan_context(app):
        assert app.state.admin_service.is_admin is not None

    printed = capsys.readouterr().out
    (started,) = [
        json.loads(line) for line in printed.splitlines() if '"app_started"' in line
    ]
    assert started["admins_configured"] == 2
    assert "31337" not in printed
    assert "42424" not in printed


def test_the_app_builds_its_admin_service_from_the_settings_only() -> None:
    source = _source("main.py")

    assert source.count("AdminService(") == 1
    assert "admin_github_ids=settings.admin_ids()" in source
    # ... and nothing else reads the setting. Only the sign-in lets an administrator
    # in while nobody new gets in. That gives no rights.
    assert _files_with("admin_ids(") == [
        "core/config.py",
        "main.py",
        "services/accounts.py",
    ]
    assert _files_with("admin_github_ids") == [
        "core/config.py",
        "main.py",
        "repositories/context.py",
        "services/accounts.py",
        "services/admin.py",
    ]


# --- Who can get which context -------------------------------------------------


def test_the_seal_never_leaves_its_module() -> None:
    # Two modules, each with a seal of its own. Neither is imported anywhere:
    # any other file that mentions it would be in this list.
    owners = ["core/no_contact.py", "repositories/context.py"]
    assert _files_with("_SEAL") == owners
    for owner in owners:
        assert _source(owner).count("_SEAL = object()") == 1


def test_the_proof_that_nothing_was_sent_is_built_in_one_place() -> None:
    issuer = _function("core/no_contact.py", "prove_no_contact")
    assert "NoContactProof(" in issuer
    calls = {
        relative: len(_calls(relative, "NoContactProof")) for relative, _ in _files()
    }
    assert {name: n for name, n in calls.items() if n} == {"core/no_contact.py": 1}


def test_grants_and_admin_contexts_are_only_built_by_their_issuers() -> None:
    for relative, _ in _files():
        for name in ("RepoGrant", "AdminContext", "LiveAdminProof"):
            calls = _calls(relative, name)
            if relative == "repositories/context.py":
                continue
            assert calls == [], (relative, name)
    # In the module itself: once each, inside the issuing function.
    assert "RepoGrant(" in _function("repositories/context.py", "issue_repo_grant")
    assert "AdminContext(" in _function(
        "repositories/context.py", "issue_admin_context"
    )
    assert "LiveAdminProof(" in _function(
        "repositories/context.py", "issue_live_admin_proof"
    )
    assert len(_calls("repositories/context.py", "RepoGrant")) == 1
    assert len(_calls("repositories/context.py", "AdminContext")) == 1
    assert len(_calls("repositories/context.py", "LiveAdminProof")) == 1


def test_a_live_proof_is_issued_in_one_place_from_githubs_own_answer() -> None:
    callers = [
        relative
        for relative, _ in _files()
        if _calls(relative, "issue_live_admin_proof")
    ]

    assert callers == ["services/admin_check.py"]
    (call,) = _calls("services/admin_check.py", "issue_live_admin_proof")
    assert {keyword.arg: ast.unparse(keyword.value) for keyword in call.keywords} == {
        "user_id": "user.user_id",
        "github_repository_id": "target.github_repository_id",
        "github_installation_id": "target.github_installation_id",
        # What GitHub reported, straight from the answer.
        "answered": "found.permission()",
        "asked_at": "asked_at",
    }
    # The comparison with "admin" is the issuer's, not the caller's.
    issuer = _function("repositories/context.py", "issue_live_admin_proof")
    assert "Permission.parse(answered) is not Permission.ADMIN" in issuer
    check = _source("services/admin_check.py")
    for own_comparison in ('== "admin"', "Permission.", "allows(", ".permissions"):
        assert own_comparison not in check, own_comparison


def test_a_grant_is_issued_in_one_place_after_the_row_was_locked() -> None:
    callers = [
        relative for relative, _ in _files() if _calls(relative, "issue_repo_grant")
    ]

    assert callers == ["repositories/tenant.py"]
    check = _function("repositories/tenant.py", "authorize_repository")
    # Lock first, then look, then issue: in this order.
    lock = check.index("with_for_update(read=True)")
    look = check.index("effective_rows(")
    issue = check.index("issue_repo_grant(")
    assert lock < look < issue
    # The lock is on the asking user's own row and nobody else's.
    locked = check[: check.index("with_for_update")]
    assert "RepoAccess.user_id == ctx.user_id" in locked
    assert "RepoAccess.repository_id == repository_id" in locked
    # What is issued is what the row holds.
    assert "held=row.permission" in check
    assert "user_id=ctx.user_id" in check


def test_the_access_check_has_one_caller() -> None:
    callers = [
        relative for relative, _ in _files() if _calls(relative, "authorize_repository")
    ]

    assert callers == ["services/repo_authz.py"]
    users = [
        relative for relative, _ in _files() if _calls(relative, "require_repo_access")
    ]
    # Giving or withdrawing consent, reading a repository, its runs, and asking for a
    # review again.
    assert users == [
        "services/consents.py",
        "services/repositories.py",
        "services/rerun.py",
        "services/run_views.py",
    ]


def test_an_admin_context_is_issued_in_one_place_from_the_session_and_settings() -> (
    None
):
    callers = [
        relative for relative, _ in _files() if _calls(relative, "issue_admin_context")
    ]

    assert callers == ["services/admin.py"]
    (call,) = _calls("services/admin.py", "issue_admin_context")
    assert {keyword.arg: ast.unparse(keyword.value) for keyword in call.keywords} == {
        "user_id": "user.user_id",
        "github_user_id": "user.github_user_id",
        "admin_github_ids": "self._admin_github_ids",
    }
    # The list is set once, in the constructor.
    source = _source("services/admin.py")
    assert source.count("self._admin_github_ids =") == 1


def test_a_system_context_is_a_named_constant_of_a_service() -> None:
    found: dict[str, list[str]] = {}
    for relative, _ in _files():
        tree = _tree(relative)
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "SystemContext"
        ]
        if not calls:
            continue
        constants = [
            node
            for node in tree.body
            if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and any(node.value is call for call in calls)
        ]
        # Every one is a module-level constant: none is built inside a
        # function, where a request could reach it.
        assert len(constants) == len(calls), relative
        for constant in constants:
            assert isinstance(constant.value, ast.Call)
            (reason,) = constant.value.args
            # A fixed word. Never something a caller supplies.
            assert isinstance(reason, ast.Constant), relative
            assert isinstance(reason.value, str), relative
            assert not constant.value.keywords, relative
        found[relative] = [ast.unparse(c.targets[0]) for c in constants]

    assert set(found) == {
        # Acts for the run of a job; no user's request reaches it.
        "llm/client.py",
        "services/access_sync.py",
        "services/accounts.py",
        "services/admin_check.py",
        # The money of everybody. The account is read from the repository.
        "services/budget.py",
        "services/consent_activation.py",
        "services/credentials.py",
        "services/installations.py",
        # Prices belong to no user. Only a command writes them.
        "services/model_prices.py",
        "services/publisher.py",
        "services/pull_requests.py",
        "services/quota_notice.py",
        "services/rerun.py",
        "services/retention.py",
        "services/reviewer.py",
        "services/run_follow_up.py",
        "services/run_processing.py",
        # Acts for the run of a job, like the one above.
        "services/sandbox_runs.py",
        "services/sessions.py",
        "services/synthetic.py",
        "services/test_writing.py",
        "services/user_tokens.py",
        "services/webhook_deliveries.py",
        "services/webhook_processing.py",
    }


# Code that acts for a signed-in user or an administrator. It must not even
# know the all-seeing context.
USER_FACING = [
    "api/deps.py",
    "api/routes/admin.py",
    "api/routes/auth.py",
    "api/routes/consent.py",
    "api/routes/health.py",
    "api/routes/me.py",
    "api/routes/repos.py",
    "api/routes/rerun.py",
    "api/routes/runs.py",
    "api/routes/usage.py",
    "api/routes/webhooks.py",
    "repositories/admin.py",
    "repositories/admin_changes.py",
    "repositories/admin_reads.py",
    "repositories/audit_log.py",
    "repositories/own_usage.py",
    "repositories/tenant.py",
    "services/admin.py",
    "services/admin_actions.py",
    "services/admin_views.py",
    "services/consents.py",
    "services/paging.py",
    "services/repo_authz.py",
    "services/repositories.py",
    "services/run_views.py",
    "services/usage_views.py",
]


@pytest.mark.parametrize("relative", USER_FACING)
def test_code_that_answers_users_never_touches_a_system_context(
    relative: str,
) -> None:
    assert "SystemContext" not in _source(relative)


def test_every_route_module_is_on_that_list() -> None:
    routes = sorted(
        f"api/routes/{path.name}"
        for path in (SOURCE_DIR / "api" / "routes").glob("*.py")
        if path.name != "__init__.py"
    )

    assert routes == [r for r in USER_FACING if r.startswith("api/routes/")]


def test_no_route_takes_a_context_from_the_request() -> None:
    # Contexts come out of dependencies and services. No route has a
    # parameter, a body model or a header that could carry one.
    for path in sorted((SOURCE_DIR / "api" / "routes").glob("*.py")):
        source = path.read_text(encoding="utf-8")
        for forbidden in (
            "UserContext",
            "RepoGrant",
            "issue_",
            "require_user",
            "require_admin",
            "require_grant",
        ):
            assert forbidden not in source, (path.name, forbidden)


# --- The data-access functions refuse the wrong caller -------------------------

ADMIN = issue_admin_context(user_id=1, github_user_id=5, admin_github_ids={5})
WRONG = [None, 7, "7", object(), SystemContext("authz_setup_tests")]


def _public(module: Any) -> list[Any]:
    return [
        value
        for name, value in sorted(vars(module).items())
        if inspect.iscoroutinefunction(value)
        and not name.startswith("_")
        and value.__module__ == module.__name__
    ]


def _fill(function: Any) -> tuple[list[Any], dict[str, Any]]:
    """Filler for everything after (session, ctx); never looked at."""
    by_position, by_keyword = [], {}
    for parameter in list(inspect.signature(function).parameters.values())[2:]:
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY:
            by_keyword[parameter.name] = 1
        else:
            by_position.append(1)
    return by_position, by_keyword


def test_the_modules_for_users_and_admins_hold_these_functions() -> None:
    assert [f.__name__ for f in _public(tenant)] == [
        "access_synced_at",
        "authorize_repository",
        "get_repository",
        "list_repositories",
    ]
    assert [f.__name__ for f in _public(audit_log)] == [
        "add_entry",
        "add_repository_entry",
        "list_entries",
    ]
    assert [f.__name__ for f in _public(admin_queries)] == ["list_all_repositories"]


@pytest.mark.parametrize("function", _public(tenant), ids=lambda f: f.__name__)
@pytest.mark.parametrize("ctx", [*WRONG, ADMIN])
async def test_tenant_queries_refuse_everything_but_their_context(
    function: Any, ctx: object
) -> None:
    by_position, by_keyword = _fill(function)

    # `None` as the session: the refusal comes before the database is used.
    with pytest.raises(TypeError, match="UserContext|RepoGrant"):
        await function(None, ctx, *by_position, **by_keyword)


async def test_a_user_context_is_not_a_grant() -> None:
    # Knowing WHO asks is not proof that they may.
    with pytest.raises(TypeError, match="RepoGrant"):
        await tenant.get_repository(None, UserContext(7))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "function",
    [
        audit_log.add_entry,
        audit_log.list_entries,
        *_public(admin_queries),
        *_public(admin_reads),
        *_public(admin_changes),
    ],
    ids=lambda f: f.__name__,
)
@pytest.mark.parametrize("ctx", [*WRONG, UserContext(7)])
async def test_admin_queries_refuse_everything_but_an_admin_context(
    function: Any, ctx: object
) -> None:
    by_position, by_keyword = _fill(function)

    with pytest.raises(TypeError, match="AdminContext"):
        await function(None, ctx, *by_position, **by_keyword)


@pytest.mark.parametrize("ctx", [*WRONG, UserContext(7), ADMIN])
async def test_a_repository_entry_is_written_with_a_grant_and_nothing_else(
    ctx: object,
) -> None:
    # Not even an administrator of CodeSage: the entry is about ONE
    # repository, and only a grant says which one and who was checked.
    by_position, by_keyword = _fill(audit_log.add_repository_entry)

    with pytest.raises(TypeError, match="RepoGrant"):
        await audit_log.add_repository_entry(
            None,  # type: ignore[arg-type]
            ctx,  # type: ignore[arg-type]
            *by_position,
            **by_keyword,
        )


def test_no_tenant_query_takes_a_user_id_as_an_argument() -> None:
    # The user is whoever the context says. There is no second way to name
    # one, so no caller can ask "as" somebody else.
    for function in _public(tenant):
        names = set(inspect.signature(function).parameters)
        assert "user_id" not in names, function.__name__
        assert "github_user_id" not in names, function.__name__
    source = _source("repositories/tenant.py")
    assert "user_id" in source
    for line in source.splitlines():
        if "user_id" in line and "==" in line:
            assert "ctx.user_id" in line, line


def test_reading_a_repository_takes_the_grant_and_no_id() -> None:
    parameters = inspect.signature(tenant.get_repository).parameters
    # The grant says which repository. The one other thing a caller may
    # say is which consent text is current (for the `reviews_enabled`
    # answer), by name only; it selects no row.
    assert list(parameters) == ["session", "ctx", "current_version"]
    assert parameters["current_version"].kind is inspect.Parameter.KEYWORD_ONLY


def test_every_tenant_read_is_built_on_the_one_definition_of_access() -> None:
    source = _source("repositories/tenant.py")

    assert "effective_rows(user_id, fresh_after)" in _function(
        "repositories/tenant.py", "_visible"
    )
    assert "_visible(ctx.user_id, ctx.fresh_after, current_version)" in _function(
        "repositories/tenant.py", "get_repository"
    )
    assert "_visible(ctx.user_id, fresh_after, current_version)" in _function(
        "repositories/tenant.py", "list_repositories"
    )
    # Nothing here selects from `repositories` on its own.
    tree = _tree("repositories/tenant.py")
    selects = [ast.unparse(call) for call in ast.walk(tree) if _is_select(call)]
    assert sorted(selects) == [
        "select(RepoAccess.repository_id)",
        "select(User.access_synced_at)",
    ]
    assert "Installation" not in source.replace("installation", "")


def _is_select(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "select"
    )


def test_check_and_read_share_one_transaction() -> None:
    tree = _tree("services/repositories.py")
    (method,) = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "get_for"
    ]
    blocks = [node for node in ast.walk(method) if isinstance(node, ast.AsyncWith)]

    # One block; the check and the read are both inside it.
    (block,) = blocks
    inside = ast.unparse(block)
    assert "session.begin()" in inside
    assert inside.index("require_repo_access(") < inside.index("get_repository(")
    assert (
        "tenant.get_repository(session, grant, current_version=self._text_version)"
        in inside
    )


def test_roles_are_compared_in_one_place() -> None:
    # No second ordering somewhere that could disagree with the first.
    for relative, source in _files():
        if relative in {"auth/permissions.py", "repositories/context.py"}:
            continue
        assert ".rank" not in source, relative
        assert "PERMISSION_LEVELS.index" not in source, relative


# --- Admin routes -------------------------------------------------------------


def _depends_on(route: APIRoute, target: Callable[..., Any]) -> bool:
    pending = list(route.dependant.dependencies)
    while pending:
        dependant = pending.pop()
        if dependant.call is target:
            return True
        pending.extend(dependant.dependencies)
    return False


def _routes(router: Any) -> list[APIRoute]:
    assert all(isinstance(route, APIRoute) for route in router.routes)
    return list(router.routes)


def test_every_admin_route_is_behind_the_one_dependency() -> None:
    routes = _routes(admin_routes.router)

    assert len(routes) >= 3
    for route in routes:
        assert route.path.startswith("/admin"), route.path
        assert _depends_on(route, get_admin), route.path
        # ... and through it, the session lookup with the CSRF check.
        assert _depends_on(route, get_optional_user), route.path
    # Named once for the whole router, so a new route cannot forget it.
    source = _source("api/routes/admin.py")
    assert "dependencies=[Depends(limit_admin), Depends(get_admin)]" in source
    assert len(_calls("api/routes/admin.py", "APIRouter")) == 1


def test_no_admin_route_lives_outside_the_admin_router(
    make_settings: SettingsFactory,
) -> None:
    for path in sorted((SOURCE_DIR / "api" / "routes").glob("*.py")):
        if path.name in {"__init__.py", "admin.py"}:
            continue
        source = path.read_text(encoding="utf-8")
        assert "/admin" not in source, path.name
        assert "get_admin," not in source, path.name
        assert "Depends(get_admin)" not in source, path.name
    served = create_app(make_settings(app_env="local")).openapi()["paths"]
    assert sorted(path for path in served if "admin" in path) == [
        "/api/v1/admin/accounts",
        "/api/v1/admin/accounts/{account_id}/budget",
        "/api/v1/admin/accounts/{account_id}/quota",
        "/api/v1/admin/audit-log",
        "/api/v1/admin/budget",
        "/api/v1/admin/budget/day",
        "/api/v1/admin/budget/month",
        "/api/v1/admin/emergency-stop",
        "/api/v1/admin/emergency-stop/lift",
        "/api/v1/admin/repositories",
        "/api/v1/admin/repositories/{repository_id}/sandbox-approval",
        "/api/v1/admin/reservations",
        "/api/v1/admin/sandbox-approvals",
        "/api/v1/admin/settings",
        "/api/v1/admin/switches/ai",
        "/api/v1/admin/switches/sandbox",
        "/api/v1/admin/switches/signups",
        "/api/v1/admin/users",
    ]


def test_every_admin_route_has_a_fixed_action_name() -> None:
    routes = _routes(admin_routes.router)
    names = [route.name for route in routes]

    assert names == [
        "admin.audit_log.read",
        "admin.repositories.read",
        "admin.settings.read",
        "admin.budget.read",
        "admin.reservations.read",
        "admin.accounts.read",
        "admin.sandbox_approvals.read",
        "admin.users.read",
        "admin.ai_switch.set",
        "admin.sandbox_switch.set",
        "admin.signups_switch.set",
        "admin.emergency_stop.set",
        "admin.emergency_stop.lift",
        "admin.day_limit.set",
        "admin.month_limit.set",
        "admin.account_limit.set",
        "admin.quota.set",
        "admin.sandbox_approval.set",
        "admin.unknown_address.request",
    ]
    assert len(set(names)) == len(names)
    for name in names:
        # What the database column accepts, and what the service checks.
        assert re.fullmatch(ACTION_PATTERN, name), name
        assert name.startswith("admin."), name
        assert len(name) <= 64, name


def test_the_catch_all_is_the_last_admin_route_and_hidden() -> None:
    *named, last = _routes(admin_routes.router)

    assert last.path == "/admin/{rest:path}"
    assert last.include_in_schema is False
    assert last.methods == {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
    # Above it: what its name says. ``read`` reads, everything else is a change, with
    # a method that needs the CSRF header.
    for route in named:
        reads = route.name.endswith(".read")
        assert route.methods in ([{"GET"}] if reads else [{"PUT"}, {"POST"}]), route
        assert route.include_in_schema is True


def test_the_admin_gate_records_before_it_lets_anything_through() -> None:
    gate = _function("services/admin.py", "authorize")

    check = gate.index("self._context_for(user)")
    refuse = gate.index("raise NotFoundError()")
    record = gate.index("audit_log.add_entry(")
    give_up = gate.rindex("raise ServiceUnavailableError(")
    let_through = gate.index("return admin")
    assert check < refuse < record < give_up < let_through
    # One way out with an admin, and it is the last line.
    assert gate.count("return admin") == 1
    assert gate.rstrip().endswith("return admin")
    # The record has its own transaction, in the usual form.
    assert "async with self._sessions() as session, session.begin():" in gate


def test_the_dependency_takes_what_it_records_from_the_route() -> None:
    gate = _function("api/deps.py", "get_admin")

    assert "action=str(route.name)" in gate
    assert "route=_route_template(str(route.path))" in gate
    # Never the address or the query string as the caller typed them.
    for forbidden in ("request.url", "query_params", "request.headers", "body("):
        assert forbidden not in gate, forbidden
    # A refusal is turned into the framework's own 404.
    assert "raise HTTPException(status_code=404) from None" in gate


def test_me_tells_who_is_an_admin_without_recording_or_granting() -> None:
    source = _source("api/routes/me.py")

    assert "is_admin=admins.is_admin(user)" in source
    assert "authorize" not in source
    assert "get_admin," not in source.replace("get_admin_service", "")
    check = _function("services/admin.py", "is_admin")
    assert "audit" not in check
    assert "return self._context_for(user) is not None" in check


# --- Admins see no credentials -------------------------------------------------

ADMIN_CODE = [
    "api/routes/admin.py",
    "repositories/admin.py",
    "repositories/admin_changes.py",
    "repositories/admin_reads.py",
    "repositories/audit_log.py",
    "services/admin.py",
    "services/admin_actions.py",
    "services/admin_views.py",
]


@pytest.mark.parametrize("relative", ADMIN_CODE)
def test_admin_code_cannot_reach_tokens_sessions_or_keys(relative: str) -> None:
    source = _source(relative)

    for forbidden in (
        "UserCredential",
        "UserSession",
        "user_credentials",
        "repositories.sessions",
        "repositories import sessions",
        "token_cipher",
        "TokenVault",
        "access_token",
        "refresh_token",
        "token_sha256",
        "csrf_token",
        "get_secret_value",
        "encryption_keys",
        "github_app_client_secret",
        "webhook_secret",
        "private_key",
        "app.github",
        "app.auth.session_tokens",
    ):
        assert forbidden not in source, (relative, forbidden)


_THE_GATE = "reviews_allowed(current_version).label('reviews_enabled')"


def test_the_admin_queries_name_their_columns_one_by_one() -> None:
    for relative in ("repositories/admin.py", "repositories/audit_log.py"):
        for call in ast.walk(_tree(relative)):
            if not _is_select(call):
                continue
            assert isinstance(call, ast.Call)
            for argument in call.args:
                # `Repository.id`, never a whole `Repository` or `User` row
                # whose columns somebody may add to later. The one value
                # that is not a column is the gate's answer, under the
                # column's name: nobody is shown the stored switch.
                if ast.unparse(argument) == _THE_GATE:
                    continue
                assert isinstance(argument, ast.Attribute), ast.unparse(call)
    tables = set(
        re.findall(r"\b([A-Z][A-Za-z]+)\.[a-z_]+\b", _source("repositories/admin.py"))
    )
    assert tables == {"Repository", "Installation"}


# --- Repository routes ---------------------------------------------------------


def test_every_repository_route_needs_a_signed_in_user_and_only_reads() -> None:
    routes = _routes(repo_routes.router)

    assert [route.path for route in routes] == ["/repos", "/repos/{repo_id}"]
    for route in routes:
        assert _depends_on(route, get_current_user), route.path
        assert route.methods == {"GET"}, route.path
        assert not _depends_on(route, get_admin), route.path


def test_the_repository_routes_ask_for_read_and_nothing_decides_elsewhere() -> None:
    source = _source("services/repositories.py")

    assert "Permission.READ" in _function("services/repositories.py", "get_for")
    # The routes pass the id on; they compare nothing themselves.
    routes = _source("api/routes/repos.py")
    for forbidden in ("permission ==", "is_admin", ".rank", "Permission."):
        assert forbidden not in routes, forbidden
    assert "UserContext(user.user_id)" in source


# --- What is logged -----------------------------------------------------------

LOGGED = {
    "services/repo_authz.py": {
        "repo_access_denied": {"user_id", "repository_id", "needed", "reason"},
    },
    "services/admin.py": {
        "admin_access_denied": {"user_id", "action"},
        "audit_entry_invalid": {"user_id"},
        "audit_write_failed": {"user_id", "action", "error_type"},
        "admin_request": {"user_id", "action", "audit_id"},
    },
}


@pytest.mark.parametrize("relative", sorted(LOGGED))
def test_new_log_lines_carry_exactly_these_fields(relative: str) -> None:
    found: dict[str, set[str]] = {}
    for node in ast.walk(_tree(relative)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "log"
        ):
            (event,) = node.args
            assert isinstance(event, ast.Constant)
            found[str(event.value)] = {str(keyword.arg) for keyword in node.keywords}

    # Ids, fixed words and counts. No name, no address, no exception text.
    assert found == LOGGED[relative]


@pytest.mark.parametrize(
    "relative",
    ["services/repositories.py", "repositories/tenant.py", "repositories/admin.py"],
)
def test_the_modules_that_handle_names_do_not_log(relative: str) -> None:
    source = _source(relative)

    assert "structlog" not in source
    assert "log." not in source


def test_failures_are_logged_by_type_never_by_message() -> None:
    source = _source("services/admin.py")

    assert "problem = type(exc).__name__" in source
    assert "str(exc)" not in source
    assert "exc_info" not in source
    assert "repr(exc)" not in source


# --- API answers are never stored ---------------------------------------------


async def test_every_api_answer_says_no_store(make_settings: SettingsFactory) -> None:
    app = create_app(make_settings())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:5174"
    ) as client:
        answers = {
            path: await client.get(path)
            for path in (
                "/api/v1/health",
                "/api/v1/no-such-address",
                "/api/v1/admin/audit-log",
                "/api/v1/repos/abc",
            )
        }
        outside = await client.get("/no-such-address")

    for path, response in answers.items():
        assert response.headers["cache-control"] == "no-store", path
    # Only the API: other addresses keep whatever they set themselves.
    assert "cache-control" not in outside.headers


def test_the_default_does_not_overwrite_a_header_a_route_set() -> None:
    source = _source("api/middleware.py")

    assert '"cache-control" not in headers' in source
    assert 'scope["path"].startswith(API_PATH_PREFIX)' in source


def test_the_recorded_route_always_carries_the_api_prefix() -> None:
    from app.api.deps import _route_template

    # Whichever of the two the framework hands out, the record reads the same.
    assert _route_template("/admin/audit-log") == "/api/v1/admin/audit-log"
    assert _route_template("/api/v1/admin/audit-log") == "/api/v1/admin/audit-log"
    assert _route_template("/admin/{rest:path}") == "/api/v1/admin/{rest:path}"


def test_documentation_mentions_the_new_routes_and_the_setting() -> None:
    text = (REPO_ROOT / "docs" / "development.md").read_text(encoding="utf-8")

    for expected in (
        "ADMIN_GITHUB_IDS",
        "/api/v1/repos",
        "/api/v1/admin/audit-log",
        "0005",
        "audit_log",
    ):
        assert expected in text, expected
