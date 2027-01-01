"""How the reviews switch is built: one gate, one writer, and the
database's own two rules.

Guard tests. They read the source and the schema and fail when a later
change opens a second way in: another module that reads the stored switch
by itself, a second place that turns it on, a migration that leaves
something behind.
"""

import ast
import dataclasses
import inspect as python_inspect
from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.models import Repository
from app.repositories import reviews
from app.repositories.context import SystemContext
from support.budget import BUDGET_GUARDS, BUDGET_TABLES
from support.database import downgrade_test_database, upgrade_test_database

BACKEND_DIR = Path(__file__).resolve().parents[1]
SOURCE_DIR = BACKEND_DIR / "src" / "app"

REVIEWS = "repositories/reviews.py"
CONSENTS = "repositories/consents.py"
INSTALLATIONS = "repositories/installations.py"
SERVICE = "services/consents.py"
MIGRATION = "migrations/versions/0008_reviews_need_consent.py"


def _source(relative: str) -> str:
    return (SOURCE_DIR / relative).read_text(encoding="utf-8")


def _function(relative: str, name: str) -> str:
    """The source of one function or method, without comments."""
    for node in ast.walk(ast.parse(_source(relative))):
        if not isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
            continue
        if node.name == name:
            return ast.unparse(node)
    raise AssertionError(f"{relative}: no function {name}")


def _modules_mentioning(word: str) -> list[str]:
    return sorted(
        path.relative_to(SOURCE_DIR).as_posix()
        for path in SOURCE_DIR.rglob("*.py")
        if word in path.read_text(encoding="utf-8")
        and not path.relative_to(SOURCE_DIR).as_posix().startswith("migrations/")
    )


def _in_order(source: str, *steps: str) -> None:
    """Each step is there, and they come in this order."""
    positions = [source.index(step) for step in steps]
    assert positions == sorted(positions), steps


# --- The database's own rules ------------------------------------------------------


def test_the_switch_is_off_by_default_and_its_moment_is_empty() -> None:
    switch = Repository.__table__.c["reviews_enabled"]
    assert switch.nullable is False
    assert switch.server_default is not None
    assert str(switch.server_default.arg) == "false"
    moment = Repository.__table__.c["reviews_disabled_at"]
    assert moment.nullable is True
    assert moment.default is None and moment.server_default is None


async def test_eighth_migration_adds_and_removes_only_its_column_and_two_triggers(
    db_engine: AsyncEngine, db_schema: None
) -> None:
    async def look() -> tuple[set[str], list[str], list[str], set[str]]:
        async with db_engine.connect() as connection:
            tables, columns = await connection.run_sync(
                lambda sync: (
                    set(inspect(sync).get_table_names()),
                    {c["name"] for c in inspect(sync).get_columns("repositories")},
                )
            )
            triggers = (
                await connection.execute(
                    text(
                        "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal "
                        "ORDER BY tgname"
                    )
                )
            ).scalars()
            functions = (
                await connection.execute(
                    text(
                        "SELECT proname FROM pg_proc JOIN pg_namespace n "
                        "ON n.oid = pronamespace WHERE n.nspname = 'public' "
                        "ORDER BY proname"
                    )
                )
            ).scalars()
            return tables, list(triggers), list(functions), columns

    after = await look()
    await downgrade_test_database(db_engine, "0007")
    try:
        before = await look()
    finally:
        await upgrade_test_database(db_engine)
    again = await look()

    # Same tables (but for those later migrations add). One column, two
    # triggers and their two functions more, and what 0010
    # and 0011 and 0012 add.
    assert after[0] - before[0] == {
        "findings",
        "tool_calls",
        "generated_tests",
        "sandbox_executions",
        "pull_requests",
        "review_runs",
        "consent_text_activations",
        *BUDGET_TABLES,
    }
    assert before[0] <= after[0]
    of_0010 = {
        "consent_text_activations_forward_only",
        "repo_consents_need_current_text",
        # 0013
        "review_runs_only_go_forward",
        "review_runs_origin_is_fixed",
        "repositories_count_switch_on",
        "webhook_deliveries_receipt_is_fixed",
    }
    for kind in (1, 2):
        assert set(after[kind]) - set(before[kind]) - of_0010 - BUDGET_GUARDS == {
            "repo_consents_revocation_disables_reviews",
            "repositories_reviews_need_consent",
        }
    assert after[3] - before[3] == {
        "reviews_disabled_at",
        "reviews_switch_on_number",
        "agreements_void_until",
        # 0019.
        "visibility_github_at",
        "visibility_received_at",
    }
    # Nothing is left behind by the way down, nothing is lost by it.
    assert set(before[1]) <= set(after[1]) and set(before[2]) <= set(after[2])
    assert before[3] <= after[3]
    assert again == after

    async with db_engine.connect() as connection:
        found = await connection.execute(
            text(
                "SELECT tgname AS name, pg_get_triggerdef(oid) AS definition "
                "FROM pg_trigger WHERE NOT tgisinternal"
            )
        )
        definitions: dict[str, str] = {row.name: row.definition for row in found}
    need = definitions["repositories_reviews_need_consent"]
    # Before the row is written, on both ways a row can come to say "on".
    assert "BEFORE INSERT OR UPDATE ON" in need and "FOR EACH ROW" in need
    off = definitions["repo_consents_revocation_disables_reviews"]
    # After a consent got its end: once, when the end is set.
    assert "AFTER UPDATE ON" in off and "FOR EACH ROW" in off
    assert "old.revoked_at IS NULL" in off and "new.revoked_at IS NOT NULL" in off


def test_the_migration_writes_no_row_and_reads_no_setting() -> None:
    migration = _source(MIGRATION)

    assert "INSERT INTO" not in migration.upper()
    assert "bulk_insert" not in migration
    assert "get_settings" not in migration and "os.environ" not in migration
    assert "from app" not in migration and "import app" not in migration
    # It never turns a switch on; the one UPDATE of its own turns some off.
    assert "reviews_enabled = true" not in migration.lower()
    assert migration.count("SET reviews_enabled = false") == 2
    # The database's rule does not know the current text (a setting), and
    # does not pretend to.
    assert "consent_text_version" not in migration.replace(
        "which consent TEXT", ""
    ).replace("also checks the version", "")


def test_the_databases_rule_is_about_the_present_installation() -> None:
    migration = _source(MIGRATION)

    # In the data fix and in the trigger: a consent given under another
    # installation is no consent for the switch.
    assert migration.count("c.installation_id = repositories.installation_id") == 1
    assert migration.count("c.installation_id = NEW.installation_id") == 1
    assert migration.count("c.revoked_at IS NULL") == 2
    # A move re-opens the question even if the switch "stays" on.
    assert "NEW.installation_id IS DISTINCT FROM OLD.installation_id" in migration


# --- One gate -------------------------------------------------------------------------


def test_the_gate_is_the_switch_and_a_consent_for_the_current_text() -> None:
    gate = _function(REVIEWS, "reviews_allowed")

    assert ("and_(_switched_on(event), _has_consent(current_version, event))") in gate
    switched = _function(REVIEWS, "_switched_on")
    # An event without a snapshot is a no; with one, the switch is on AND
    # has the number of the snapshot.
    _in_order(
        switched,
        "if event is None:",
        "return Repository.reviews_enabled.is_(True)",
        "if event.authorized_switch_on_number is None:",
        "return false()",
        "and_(Repository.reviews_enabled, Repository.reviews_switch_on_number == "
        "event.authorized_switch_on_number)",
    )
    # Not knowing the current text is a no, for every repository.
    _in_order(gate, "if current_version is None:", "return false()", "and_(")
    # "A consent" is the one definition from the consent module.
    has = _function(REVIEWS, "_has_consent")
    _in_order(
        has,
        "repositories_with_consent(current_version)",
        "if event.authorized_consent_id is None:",
        "return false()",
        "repositories_with_consent(current_version, "
        "granted_before=event.received_at, consent_id=event.authorized_consent_id)",
    )
    assert "active_consents(current_version)" in _function(
        CONSENTS, "repositories_with_consent"
    )


def test_the_stored_switch_is_read_in_one_place() -> None:
    # The gate reads it. The installation store carries it over when a
    # repository's row is rewritten (and only ever to "off" or "as it
    # was"). Nobody else looks at the column: everybody asks the gate.
    assert _modules_mentioning("Repository.reviews_enabled") == [
        INSTALLATIONS,
        REVIEWS,
    ]
    assert _source(REVIEWS).count("Repository.reviews_enabled") == 2
    assert _function(REVIEWS, "_switched_on").count("Repository.reviews_enabled") == 2
    store = _source(INSTALLATIONS)
    assert '"reviews_enabled": True' not in store
    assert "reviews_enabled=True" not in store


def test_every_answer_that_shows_the_switch_shows_the_gates_answer() -> None:
    shown = "reviews_allowed(current_version).label('reviews_enabled')"

    assert shown in _function("repositories/tenant.py", "_visible")
    assert shown in _function("repositories/admin.py", "list_all_repositories")
    # ... and the consent state asks the same gate.
    assert "reviews.reviews_allowed_for_grant(" in _function(SERVICE, "_state")
    assert "select(reviews_allowed(current_version))" in _function(
        REVIEWS, "reviews_allowed_for_grant"
    )
    assert "reviews_allowed(current_version).label('allowed')" in _function(
        REVIEWS, "review_gate_for_repository"
    )
    assert _modules_mentioning("reviews_allowed(") == [
        "repositories/admin.py",
        # Before a sandbox approval.
        "repositories/admin_changes.py",
        # Before a comment about a blocked run.
        "repositories/review_intake.py",
        "repositories/review_runs.py",
        REVIEWS,
        "repositories/tenant.py",
    ]


def test_the_services_are_told_the_current_text_once_at_startup() -> None:
    main = _source("main.py")

    assert "current_text = app.state.consent_service.current_version" in main
    assert main.count("text_version=current_text") == 3
    # A service built without it shows every switch as off.
    for relative, cls in (
        ("services/repositories.py", "RepositoryService"),
        ("services/admin.py", "AdminService"),
    ):
        tree = ast.parse(_source(relative))
        (init,) = [
            node
            for owner in ast.walk(tree)
            if isinstance(owner, ast.ClassDef) and owner.name == cls
            for node in owner.body
            if isinstance(node, ast.FunctionDef) and node.name == "__init__"
        ]
        assert "text_version: str | None=None" in ast.unparse(init.args), cls


def test_the_gate_for_jobs_takes_the_system_and_no_user() -> None:
    signature = python_inspect.signature(reviews.review_gate_for_repository)

    assert signature.parameters["ctx"].annotation is SystemContext
    # The current text has to be said, by name: no default that could go
    # stale, and no "None" that a job could pass by accident.
    version = signature.parameters["current_version"]
    assert version.kind is python_inspect.Parameter.KEYWORD_ONLY
    assert version.default is python_inspect.Parameter.empty
    assert version.annotation is str
    # No consent is said before "switched off": whoever has no consent is
    # told nothing about the switch. Both gates give their answer there.
    _in_order(
        _function(REVIEWS, "_answer"), "not has_consent", "NO_CONSENT", "SWITCHED_OFF"
    )
    answer = "_answer(has_consent=row.has_consent, allowed=row.allowed)"
    for name in ("review_gate_for_repository", "review_gate_for_event"):
        assert answer in _function(REVIEWS, name), name


def test_the_gate_for_an_event_needs_the_moment_and_takes_no_lock() -> None:
    signature = python_inspect.signature(reviews.review_gate_for_event)

    assert signature.parameters["ctx"].annotation is SystemContext
    for name in (
        "github_installation_id",
        "github_repository_id",
        "event",
        "current_version",
    ):
        parameter = signature.parameters[name]
        assert parameter.kind is python_inspect.Parameter.KEYWORD_ONLY, name
        assert parameter.default is python_inspect.Parameter.empty, name
        assert "None" not in str(parameter.annotation), name
    gate = _function(REVIEWS, "review_gate_for_event")
    # Both halves of the answer know when the event arrived.
    assert "reviews_allowed(current_version, event=event).label('allowed')" in gate
    assert "_has_consent(current_version, event).label('has_consent')" in gate
    # What the record says has no default that could stand in for it.
    for field in dataclasses.fields(reviews.ReceivedEvent):
        assert field.default is dataclasses.MISSING, field.name
        assert field.default_factory is dataclasses.MISSING, field.name
    # One statement, one snapshot, no lock.
    assert gate.count("session.execute(") == 1
    for lock in ("with_for_update", "_take_turns", "_hold_repository"):
        assert lock not in gate, lock


# --- One writer -----------------------------------------------------------------------


def test_one_function_switches_on_and_the_modules_that_reach_it_are_these() -> None:
    assert _modules_mentioning("reviews_enabled=True") == [REVIEWS]
    assert _source(REVIEWS).count("reviews_enabled=True") == 1
    assert "reviews_enabled=True" in _function(REVIEWS, "enable_reviews")
    # The data function, the service above it, the route above that. No
    # event handler, no job, no admin route.
    assert _modules_mentioning("enable_reviews(") == [
        "api/routes/consent.py",
        REVIEWS,
        SERVICE,
    ]
    assert _modules_mentioning("disable_reviews(") == [
        "api/routes/consent.py",
        REVIEWS,
        SERVICE,
    ]
    # Consent never switches anything (the other half of the same rule).
    assert "reviews_enabled" not in _source(CONSENTS)


def test_switching_on_checks_locks_compares_then_writes() -> None:
    enable = _function(REVIEWS, "enable_reviews")

    _in_order(
        enable,
        "_require_admin_grant(session, ctx)",
        "_require_proof(grant, proof, now)",
        "_take_turns(session, grant.repository_id)",
        "skip_locked=True, of=Installation",
        "_hold_repository(session, grant.repository_id)",
        "_place(grant)",
        "allows(place.permission, Permission.ADMIN)",
        "_require_same_place(checked, place)",
        "consent_ended_since(session, grant, checked.asked_at)",
        "Repository.reviews_disabled_at >= checked.asked_at",
        "active_consent_for_grant(session, grant, current_version=current_version)",
        "if consent is None:",
        "reviews_enabled=True",
    )
    # Nothing here waits behind an installation event.
    assert "with_for_update(read=True, skip_locked=True, of=Installation)" in enable
    hold = _function(CONSENTS, "_hold_repository")
    assert "skip_locked=True" in hold and "ConsentBusyError" in hold


def test_switching_off_needs_no_proof_and_always_records_the_moment() -> None:
    disable = _function(REVIEWS, "disable_reviews")

    assert "proof" not in disable.replace("Needs no proof", "")
    _in_order(
        disable,
        "_require_admin_grant(session, ctx)",
        "_take_turns(session, grant.repository_id)",
        "_hold_repository(session, grant.repository_id)",
        "reviews_enabled=False",
    )
    # Never moves backwards, and is written whatever the switch was.
    assert "func.greatest(now, Repository.reviews_disabled_at)" in disable
    assert ".where(Repository.id == grant.repository_id)" in disable
    assert "Repository.reviews_enabled" not in disable


def test_whoever_ends_a_consent_holds_the_repository_first() -> None:
    # The database switches the reviews off when a consent ends, which
    # writes the repository's row. A person's request takes that row
    # without waiting (or answers "busy"); an event, which may wait, takes
    # the rows of all its repositories before it ends their consents.
    for name in ("withdraw_consent", "withdraw_consent_unverified"):
        function = _function(CONSENTS, name)
        _in_order(function, "_take_turns(", "_hold_repository(", "_end_by_user(")
    for name in ("end_invalid_consents", "end_consents_given_until"):
        function = _function(CONSENTS, name)
        assert function.index("_lock_repositories_with_open_consents(") < (
            function.index("update(RepoConsent)")
        ), name
    # Repositories of other installations: the same, by their names.
    elsewhere = _function(CONSENTS, "end_consents_of_repositories_seen_elsewhere")
    _in_order(
        elsewhere,
        ".order_by(Repository.id)",
        ".with_for_update(key_share=True)",
        "update(RepoConsent)",
    )
    lock = _function(CONSENTS, "_lock_repositories_with_open_consents")
    # In one order for everybody, and without "skip": an event waits.
    assert ".order_by(Repository.id)" in lock
    assert "skip_locked" not in lock


# --- The service ----------------------------------------------------------------------


def _method(relative: str, name: str) -> ast.AsyncFunctionDef:
    for node in ast.walk(ast.parse(_source(relative))):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{relative}: no method {name}")


def test_reviews_are_never_switched_on_without_githubs_yes() -> None:
    enable = ast.unparse(_method(SERVICE, "enable_reviews"))

    _in_order(
        enable,
        "self._target(user, repository_id)",
        "if not state.active:",
        "raise ConsentRequiredError()",
        "self._ask_github(",
        "if check.verdict is not Verdict.ADMIN or check.proof is None:",
        "raise self._refusal(check)",
        "require_repo_access(",
        "reviews.enable_reviews(",
    )
    assert "Permission.ADMIN" in enable[enable.index("require_repo_access(") :]
    # What is passed on is GitHub's own answer and the service's own
    # version; nothing of the request's.
    assert "proof=check.proof" in enable
    assert "current_version=self._texts.current_version" in enable
    # No way around GitHub's silence here: that exists for withdrawing only.
    for fallback in ("unverified", "UNAVAILABLE", "fallback", "record_admin_action"):
        assert fallback not in enable, fallback


def test_github_is_asked_while_no_transaction_is_open() -> None:
    function = _method(SERVICE, "enable_reviews")

    assert "_ask_github(" in ast.unparse(function)
    for block in ast.walk(function):
        if isinstance(block, ast.AsyncWith):
            assert "_ask_github(" not in ast.unparse(block)


def test_switching_off_never_asks_github() -> None:
    disable = ast.unparse(_method(SERVICE, "disable_reviews"))

    for question in ("_ask_github", "_verifier", "verify(", "_target("):
        assert question not in disable, question
    # One transaction: the check and the write.
    blocks = [
        node
        for node in ast.walk(_method(SERVICE, "disable_reviews"))
        if isinstance(node, ast.AsyncWith)
    ]
    assert len(blocks) == 1
    inside = ast.unparse(blocks[0])
    _in_order(
        inside,
        "session.begin()",
        "require_repo_access(",
        "Permission.ADMIN",
        "reviews.disable_reviews(session, grant, now=now)",
    )


@pytest.mark.parametrize("name", ["enable_reviews", "disable_reviews"])
def test_a_switch_is_logged_with_ids_and_nothing_else(name: str) -> None:
    method = ast.unparse(_method(SERVICE, name))
    event = "reviews_enabled" if name == "enable_reviews" else "reviews_disabled"

    assert (
        f"log.info('{event}', user_id=user.user_id, repository_id=repository_id)"
        in method
    )
    assert method.count("log.") == 1


def test_the_route_decides_nothing() -> None:
    route = _function("api/routes/consent.py", "switch_repository_reviews")

    # True: the long way. Anything else the model let through: off.
    _in_order(
        route,
        "response.headers['Cache-Control'] = 'no-store'",
        "if body.enabled:",
        "service.enable_reviews(user, repo_id)",
        "service.disable_reviews(user, repo_id)",
    )
    assert "Depends(get_current_user)" in route
    # The service is all it talks to.
    plain = route.replace("RepositoryConsentService", "").replace(
        "get_repository_consent_service", ""
    )
    for direct in ("session", "github", "Repository", "select(", "reviews."):
        assert direct not in plain, direct
