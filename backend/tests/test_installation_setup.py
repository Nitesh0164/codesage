"""Guards for the installation code: who may import what, what is never
written to a log, and that no event can switch a repository on."""

import ast
from pathlib import Path

import pytest

from app.models import Base, Installation, Repository, WebhookDelivery
from support.database import BACKEND_DIR

SOURCE_DIR = BACKEND_DIR / "src" / "app"

# Packages that may build SQL. Everything else only passes sessions around.
SQL_LAYERS = {"repositories", "models", "migrations"}
SQL_FILES = {"core/database.py"}


def _imports(path: Path) -> set[str]:
    """Every module a file imports, as dotted names."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
    return names


def _sources() -> list[tuple[str, Path]]:
    return [
        (path.relative_to(SOURCE_DIR).as_posix(), path)
        for path in sorted(SOURCE_DIR.rglob("*.py"))
    ]


# --- Layers --------------------------------------------------------------------


def test_only_the_data_access_layer_builds_sql() -> None:
    # Services own the transaction (`session.begin()`), so they may import
    # the session types, and a command may catch a database error. Building
    # a query (select, insert, text, ...) is for the data-access layer.
    allowed_elsewhere = {"sqlalchemy.ext.asyncio", "sqlalchemy.exc"}
    offenders = []
    for relative, path in _sources():
        if relative.split("/")[0] in SQL_LAYERS or relative in SQL_FILES:
            continue
        used = {
            name
            for name in _imports(path)
            if name.split(".")[0] in {"sqlalchemy", "asyncpg", "alembic"}
        }
        if used - allowed_elsewhere:
            offenders.append((relative, sorted(used - allowed_elsewhere)))

    assert offenders == []


@pytest.mark.parametrize(
    ("package", "forbidden"),
    [
        # Bottom layer: nothing of ours above it.
        ("models", ("app.repositories", "app.services", "app.api", "app.jobs")),
        ("models", ("app.github", "app.cli", "app.llm")),
        # Data access: models only. No GitHub types, no services.
        ("repositories", ("app.services", "app.api", "app.jobs", "app.cli")),
        ("repositories", ("app.github", "app.llm")),
        # Services are called by entry points, never the other way round.
        ("services", ("app.api", "app.cli")),
        # The GitHub package knows nothing about the database.
        ("github", ("app.models", "app.repositories", "app.services", "app.api")),
    ],
)
def test_layers_import_downwards_only(package: str, forbidden: tuple[str, ...]) -> None:
    offenders = [
        (relative, name)
        for relative, path in _sources()
        if relative.startswith(f"{package}/")
        for name in _imports(path)
        if name.startswith(forbidden)
    ]

    assert offenders == []


def test_routes_do_not_reach_past_the_services() -> None:
    offenders = [
        (relative, name)
        for relative, path in _sources()
        if relative.startswith("api/routes/")
        for name in _imports(path)
        if name.startswith(("app.repositories", "app.models", "sqlalchemy"))
    ]

    assert offenders == []


def _data_access_modules() -> list[Path]:
    """Every module of the data-access layer that holds queries."""
    return sorted(
        path
        for path in (SOURCE_DIR / "repositories").glob("*.py")
        if path.name not in {"__init__.py", "context.py"}
    )


# For a signed-in user: the user, or the proof of a check made for them.
# For an administrator: the proof of the admin check. Never a SystemContext.
_FIRST_STATEMENT = {
    # Written by the system, read with any grant.
    "findings.py": {"_require(ctx)", "grant = require_grant(session, ctx)"},
    "generated_tests.py": {"_require(ctx)", "grant = require_grant(session, ctx)"},
    "rerun.py": {"_require(ctx)", "grant = require_grant(session, ctx)"},
    # What a run did cost is read with any grant, the rest by the system.
    "usage_ledger.py": {"_require(ctx)", "grant = require_grant(session, ctx)"},
    # A user's own account, looked up from who asks.
    "own_usage.py": {"user = require_user(ctx)"},
    "tenant.py": {"require_user(ctx)", "require_grant(session, ctx)"},
    # The audit log: an administrator of CodeSage, or (for the one entry
    # about a repository's own administrator) the grant of that request.
    "audit_log.py": {"require_admin(ctx)", "grant = require_grant(session, ctx)"},
    "admin.py": {"require_admin(ctx)"},
    "admin_changes.py": {"require_admin(ctx)"},
    "admin_reads.py": {"require_admin(ctx)"},
    # Consent: given and withdrawn with a grant that carries "admin", read
    # with any grant or by the system, ended by the system.
    "consents.py": {
        "grant = _require_admin_grant(session, ctx)",
        "grant = require_grant(session, ctx)",
        "_require(ctx)",
    },
    # The reviews switch: changed with a grant that carries "admin", read
    # with any grant, and asked by the system (the gate).
    "reviews.py": {
        "grant = _require_admin_grant(session, ctx)",
        "grant = require_grant(session, ctx)",
        "_require(ctx)",
    },
    # What became of pull request events: written by the system, read with
    # any grant.
    "review_runs.py": {"grant = require_grant(session, ctx)", "_require(ctx)"},
}


def test_every_data_access_function_takes_a_context() -> None:
    # CLAUDE.md: repository-layer functions require a user or an explicit
    # SystemContext. Checked on the signatures, so a new function cannot
    # forget it.
    counted = {}
    for path in _data_access_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = [
            node
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and not node.name.startswith("_")
        ]
        counted[path.name] = len(functions)
        for function in functions:
            arguments = [argument.arg for argument in function.args.args]
            assert arguments[:2] == ["session", "ctx"], function.name
            first = (
                function.body[1] if ast.get_docstring(function) else function.body[0]
            )
            # Which check a module may open with. Everything acts for the
            # system, except the three modules named here.
            allowed = _FIRST_STATEMENT.get(path.name, {"_require(ctx)"})
            assert ast.unparse(first) in allowed, function.name

    assert set(counted) == {
        "account_quotas.py",
        "admin.py",
        "admin_changes.py",
        "admin_reads.py",
        "app_settings.py",
        "audit_log.py",
        "budget_reserve.py",
        "budget_settle.py",
        "budgets.py",
        "consent_activations.py",
        "consents.py",
        "findings.py",
        "generated_tests.py",
        "own_usage.py",
        "tenant.py",
        "installations.py",
        "model_prices.py",
        "repo_access.py",
        "rerun.py",
        "review_intake.py",
        "review_runs.py",
        "reviews.py",
        "run_processing.py",
        "sandbox_executions.py",
        "sessions.py",
        "skipped_runs.py",
        "system_audit.py",
        "usage_ledger.py",
        "user_credentials.py",
        "users.py",
        "webhook_deliveries.py",
    }
    assert counted["installations.py"] >= 7
    assert counted["webhook_deliveries.py"] >= 9
    assert counted["sessions.py"] >= 7
    assert counted["user_credentials.py"] >= 6
    assert counted["users.py"] >= 9
    assert counted["repo_access.py"] >= 5
    assert counted["tenant.py"] >= 4
    # Exactly three: add an entry (as an administrator of CodeSage, or
    # with the grant of a repository's administrator), and read.
    assert counted["audit_log.py"] == 3
    # Exactly one: what CodeSage did by itself. It is not in audit_log.py, because
    # that module answers people and knows no SystemContext.
    assert counted["system_audit.py"] == 1
    assert counted["admin.py"] >= 1
    # Exactly three: which text is in force; lock, and put a newer one there.
    assert counted["consent_activations.py"] == 3
    # Exactly five: switch on, switch off, and the gate for a grant, for
    # the system and for an event that waited.
    assert counted["reviews.py"] == 5
    # Exactly seven: record a skipped event, read one or a page for a user, read
    # for the manual check, and three that say yes or no: for the budget, before
    # every call to GitHub or OpenAI, and before every container of the sandbox.
    assert counted["review_runs.py"] == 7
    # What waits, taking it, its end; the end of what nobody finished (one run, and
    # all that are too old), and the purge.
    assert counted["sandbox_executions.py"] == 6
    # The account and its turn, the known run, the count, the new run; the
    # place of a comment, its turn, its claim; ending what is replaced.
    assert counted["review_intake.py"] == 9
    # Start, commits, how many files, known commits, end; what waits and what is
    # overdue.
    assert counted["run_processing.py"] == 7
    # Findings, a tool call, the purge, what was said before; two to read for a
    # user.
    assert counted["findings.py"] == 6
    # Exactly six: the turn of a run, its tokens, a new entry, what a call was
    # charged, whether a real model answered, and the calls of a run for a user.
    # None changes or deletes one.
    assert counted["usage_ledger.py"] == 6
    # Opens budget periods and reads.
    assert counted["budgets.py"] == 3
    # The clock, the account, the money, the reservation, the dispatch.
    assert counted["budget_reserve.py"] == 5
    # Two ways to lock, the price, the money, the end.
    assert counted["budget_settle.py"] == 5
    # Exactly three: read the switches, hold the one for new users, and pull the
    # emergency stop. Code never lifts a stop and never turns AI on.
    assert counted["app_settings.py"] == 3
    assert counted["model_prices.py"] == 3
    assert counted["account_quotas.py"] == 2


def test_data_access_functions_never_commit() -> None:
    # The service decides what belongs to one transaction.
    for path in _data_access_modules():
        source = path.read_text(encoding="utf-8")

        assert ".commit(" not in source, path.name
        assert ".begin(" not in source, path.name
        assert ".rollback(" not in source, path.name


def test_handlers_open_no_transaction_and_the_processor_one_per_step() -> None:
    source = (SOURCE_DIR / "services" / "installations.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    service = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "InstallationSyncService"
    )
    blocks = {
        method.name: sum(
            isinstance(node, ast.AsyncWith)
            and any("session.begin()" in ast.unparse(item) for item in node.items)
            for node in ast.walk(method)
        )
        for method in service.body
        if isinstance(method, ast.AsyncFunctionDef)
    }

    # Since Phase 1.4 a handler works inside the transaction of the
    # delivery it handles: it opens none of its own and never commits, so
    # its changes and the "processed" mark are committed together.
    assert set(blocks.values()) == {0}
    assert set(blocks) >= {"on_installation", "on_installation_repositories"}
    for forbidden in (".commit(", ".rollback(", "session.begin(", "sessionmaker"):
        assert forbidden not in source, forbidden

    # The processor owns the transactions: exactly one per step.
    processing = (SOURCE_DIR / "services" / "webhook_processing.py").read_text(
        encoding="utf-8"
    )
    processor = next(
        node
        for node in ast.parse(processing).body
        if isinstance(node, ast.ClassDef) and node.name == "WebhookProcessor"
    )
    steps = {
        method.name: sum(
            isinstance(node, ast.AsyncWith)
            and any("session.begin()" in ast.unparse(item) for item in node.items)
            for node in ast.walk(method)
        )
        for method in processor.body
        if isinstance(method, ast.AsyncFunctionDef)
    }
    assert steps == {
        # Opens no transaction itself: it calls the three steps below.
        "process": 0,
        "_start_attempt": 1,
        "_run_attempt": 1,
        "_note_failure": 1,
        "recover": 1,
    }
    assert ".commit(" not in processing


# --- The two switches ----------------------------------------------------------


def test_both_switches_default_to_off_in_model_and_database() -> None:
    for name in ("reviews_enabled", "sandbox_approved"):
        column = Repository.__table__.c[name]
        assert column.nullable is False
        assert column.default is not None
        assert column.default.arg is False
        assert column.server_default is not None
        assert str(column.server_default.arg) == "false"


def test_no_webhook_code_can_switch_a_repository_on() -> None:
    # Read from the source: nowhere in the event path is either switch
    # given the value True. (The behaviour is tested as well; this catches
    # the one-word mistake before it runs.)
    for relative in (
        "repositories/installations.py",
        "services/installations.py",
        "jobs/webhooks.py",
        "github/webhook_payloads.py",
    ):
        tree = ast.parse((SOURCE_DIR / relative).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg in (
                "reviews_enabled",
                "sandbox_approved",
            ):
                assert ast.unparse(node.value) == "False", (relative, node.lineno)
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=True):
                    if isinstance(key, ast.Constant) and key.value in (
                        "reviews_enabled",
                        "sandbox_approved",
                    ):
                        text = ast.unparse(value)
                        assert "True" not in text, (relative, node.lineno)
                        assert "true()" not in text, (relative, node.lineno)


def test_payload_models_cannot_carry_a_switch() -> None:
    # Even if GitHub (or anyone with the secret) sent such a field, there
    # is no place for it to land.
    source = (SOURCE_DIR / "github" / "webhook_payloads.py").read_text(encoding="utf-8")

    assert "reviews_enabled" not in source
    assert "sandbox_approved" not in source
    assert 'extra="ignore"' in source


# --- Models ----------------------------------------------------------------------


def test_tables_and_their_keys() -> None:
    assert set(Base.metadata.tables) == {
        "account_quotas",
        "app_settings",
        "audit_log",
        "budget_periods",
        "budget_reservations",
        "consent_text_activations",
        "findings",
        "generated_tests",
        "sandbox_executions",
        "installations",
        "model_prices",
        "pull_requests",
        "repo_access",
        "repo_consents",
        "repositories",
        "review_runs",
        "sessions",
        "tool_calls",
        "usage_ledger",
        "user_credentials",
        "users",
        "webhook_deliveries",
    }
    assert WebhookDelivery.__table__.c.delivery_id.unique is True
    # Deliveries point at nothing: they are recorded before any handler has
    # created the installation they are about.
    assert not WebhookDelivery.__table__.foreign_keys
    assert Installation.__table__.c.github_installation_id.unique is True
    assert Repository.__table__.c.github_repository_id.unique is True
    (foreign_key,) = Repository.__table__.c.installation_id.foreign_keys
    assert foreign_key.column is Installation.__table__.c.id
    assert foreign_key.ondelete == "RESTRICT"


def test_every_timestamp_column_keeps_its_time_zone() -> None:
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if column.name.endswith("_at"):
                assert getattr(column.type, "timezone", False) is True, column


def test_installation_is_active_only_when_neither_suspended_nor_uninstalled() -> None:
    from support.installations import at

    def build(**values: object) -> Installation:
        return Installation(
            github_installation_id=1,
            account_id=1,
            account_login="x",
            account_type="User",
            repository_selection="all",
            github_updated_at=at(0),
            **values,
        )

    assert build().is_active is True
    assert build(suspended_at=at(1)).is_active is False
    assert build(uninstalled_at=at(1)).is_active is False


# --- Logs ------------------------------------------------------------------------


def test_installation_code_never_logs_names_or_payload_values() -> None:
    # Log calls pass ids, event names, counts and outcomes. Account and
    # repository names can be private; payloads and bodies always are.
    forbidden = {
        "payload",
        "body",
        "raw_body",
        "login",
        "account_login",
        "full_name",
        "name",
        "repositories",
        "secret",
        "signature",
    }
    for relative in (
        "services/installations.py",
        "services/synthetic.py",
        "repositories/installations.py",
        "jobs/webhooks.py",
        "jobs/worker.py",
    ):
        tree = ast.parse((SOURCE_DIR / relative).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            is_log_call = (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "log"
            )
            if is_log_call:
                assert isinstance(node, ast.Call)
                keywords = {keyword.arg for keyword in node.keywords}
                assert not keywords & forbidden, (relative, node.lineno)


def test_check_command_talks_to_this_machine_only() -> None:
    source = (SOURCE_DIR / "cli" / "installation_check.py").read_text(encoding="utf-8")

    # It posts through the helper of the webhook check (127.0.0.1) and has
    # no address of its own.
    assert "from app.github.webhook_check import Answer, post, signed_headers" in source
    assert "api.github.com" not in source
    assert "http://" not in source
    assert "https://" not in source
