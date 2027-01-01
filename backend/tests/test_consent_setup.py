"""How consent is built: the table, the one definition of "has consent",
and the places that may touch it.

Guard tests. They read the source and the schema and fail when a later
change opens a second way in: another module that writes consents, a
handler that forgets to end them, a migration that leaves a row behind.
"""

import ast
import re
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.routes import consent as consent_routes
from app.models import Base, RepoConsent, Repository
from app.models.audit_log import ACTION_PATTERN
from app.repositories import consents
from support.budget import BUDGET_TABLES
from support.database import (
    APP_TABLES,
    downgrade_test_database,
    upgrade_test_database,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
SOURCE_DIR = BACKEND_DIR / "src" / "app"

CONSENTS = "repositories/consents.py"
EVENTS = "services/installations.py"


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
    )


# --- The table ---------------------------------------------------------------------


def test_the_table_holds_what_the_rules_ask_for_and_who_ended_it() -> None:
    columns = {column.name: column for column in RepoConsent.__table__.columns}

    assert list(columns) == [
        "id",
        # CLAUDE.md: repository, user, consent_text_version, granted_at,
        # revoked_at.
        "repository_id",
        "installation_id",
        "granted_by_user_id",
        "granted_by_github_user_id",
        "consent_text_version",
        "granted_at",
        "revoked_at",
        "revoked_by_user_id",
        "revoke_reason",
    ]
    required = {name for name, column in columns.items() if not column.nullable}
    assert required == set(columns) - {
        "revoked_at",
        "revoked_by_user_id",
        "revoke_reason",
    }
    # No text of any kind beyond a version and a reason: no code, no
    # repository name, no login.
    assert {
        name for name, column in columns.items() if column.type.python_type is str
    } == {"consent_text_version", "revoke_reason"}


def test_no_default_ever_fills_in_a_consent() -> None:
    for column in RepoConsent.__table__.columns:
        if column.name == "id":
            continue
        # Who, what and when are always written by the code that records
        # the consent. Nothing is assumed.
        assert column.default is None, column.name
        assert column.server_default is None, column.name


def test_nothing_a_consent_points_at_can_disappear() -> None:
    keys = {
        key.parent.name: (key.column.table.name, key.ondelete)
        for key in RepoConsent.__table__.foreign_keys
    }

    assert keys == {
        "repository_id": ("repositories", "RESTRICT"),
        "installation_id": ("installations", "RESTRICT"),
        "granted_by_user_id": ("users", "RESTRICT"),
        "revoked_by_user_id": ("users", "RESTRICT"),
    }


def test_reviews_stay_off_by_default() -> None:
    # Consent is the first of two switches; the second one is off as well.
    for name in ("reviews_enabled", "sandbox_approved"):
        column = Repository.__table__.c[name]
        assert column.server_default is not None
        assert str(column.server_default.arg) == "false", name


async def test_sixth_migration_adds_and_removes_only_the_consent_table(
    db_engine: AsyncEngine, db_schema: None
) -> None:
    async def look() -> tuple[set[str], list[str], list[str]]:
        async with db_engine.connect() as connection:
            tables = await connection.run_sync(
                lambda sync: set(inspect(sync).get_table_names())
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
            return tables, list(triggers), list(functions)

    await downgrade_test_database(db_engine, "0005")
    try:
        tables, triggers, functions = await look()
        # Without what this migration and the later ones add.
        later = {"repo_consents", "review_runs", "consent_text_activations"}
        later |= {"pull_requests", "findings", "tool_calls", *BUDGET_TABLES}
        later |= {"generated_tests", "sandbox_executions"}
        assert tables == {"alembic_version", *APP_TABLES} - later
        # Nothing is left behind: its trigger and function are gone too.
        assert triggers == ["audit_log_append_only"]
        assert functions == ["audit_log_refuse_change"]
    finally:
        await upgrade_test_database(db_engine)

    tables, triggers, functions = await look()
    assert tables == {"alembic_version", *APP_TABLES}
    assert triggers == [
        "app_settings_guard",
        "audit_log_append_only",
        "budget_periods_books_balance",
        "budget_periods_guard",
        "budget_reservations_books_balance",
        "budget_reservations_charge",
        "budget_reservations_guard",
        "budget_reservations_overrun",
        "consent_text_activations_forward_only",
        "model_prices_append_only",
        "repo_consents_need_current_text",
        "repo_consents_record_only",
        "repo_consents_revocation_disables_reviews",
        "repositories_count_switch_on",
        "repositories_reviews_need_consent",
        "review_runs_only_go_forward",
        "review_runs_origin_is_fixed",
        "webhook_deliveries_receipt_is_fixed",
    ]
    assert functions == [
        "app_settings_guard",
        "audit_log_refuse_change",
        "budget_books_balance",
        "budget_periods_guard",
        "budget_reservations_charge",
        "budget_reservations_guard",
        "budget_reservations_overrun",
        "consent_text_activations_forward_only",
        "model_prices_append_only",
        "repo_consents_keep_record",
        "repo_consents_need_current_text",
        "repo_consents_revocation_disables_reviews",
        "repositories_count_switch_on",
        "repositories_reviews_need_consent",
        "review_runs_only_go_forward",
        "review_runs_origin_is_fixed",
        "webhook_deliveries_receipt_is_fixed",
    ]
    async with db_engine.connect() as connection:
        indexes, keys, checks, rows = await connection.run_sync(
            lambda sync: (
                inspect(sync).get_indexes("repo_consents"),
                inspect(sync).get_foreign_keys("repo_consents"),
                inspect(sync).get_check_constraints("repo_consents"),
                sync.execute(text("SELECT count(*) FROM repo_consents")).scalar_one(),
            )
        )
        trigger = (
            await connection.execute(
                text(
                    "SELECT pg_get_triggerdef(oid) FROM pg_trigger "
                    "WHERE tgname = 'repo_consents_record_only'"
                )
            )
        ).scalar_one()
    # The migration itself gives nobody a consent.
    assert rows == 0
    assert {key["options"]["ondelete"] for key in keys} == {"RESTRICT"}
    assert sorted(key["referred_table"] for key in keys) == [
        "installations",
        "repositories",
        "users",
        "users",
    ]
    by_name = {index["name"]: index for index in indexes}
    assert set(by_name) == {
        "ix_repo_consents_repository_id",
        "ix_repo_consents_installation_id",
        "uq_repo_consents_unrevoked_repository",
    }
    one_open = by_name["uq_repo_consents_unrevoked_repository"]
    assert one_open["unique"] is True
    assert one_open["column_names"] == ["repository_id"]
    assert "revoked_at IS NULL" in one_open["dialect_options"]["postgresql_where"]
    assert {check["name"] for check in checks} == {
        "ck_repo_consents_version_looks_like_a_version",
        "ck_repo_consents_revoke_reason_known",
        "ck_repo_consents_revocation_is_complete",
        "ck_repo_consents_revoked_after_granted",
        "ck_repo_consents_only_a_withdrawal_names_a_user",
    }
    # Before the change, for every row, on UPDATE and on DELETE.
    assert "BEFORE DELETE OR UPDATE ON" in trigger
    assert "FOR EACH ROW" in trigger


async def test_seventh_migration_changes_only_the_list_of_reasons(
    db_engine: AsyncEngine, db_schema: None
) -> None:
    async def look() -> tuple[set[str], dict[str, str], list[str]]:
        async with db_engine.connect() as connection:
            tables, checks = await connection.run_sync(
                lambda sync: (
                    set(inspect(sync).get_table_names()),
                    inspect(sync).get_check_constraints("repo_consents"),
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
            return (
                tables,
                {check["name"] or "": check["sqltext"] for check in checks},
                list(triggers),
            )

    # Compared at 0007 itself: later migrations add things of their own.
    await downgrade_test_database(db_engine, "0007")
    try:
        after = await look()
        await downgrade_test_database(db_engine, "0006")
        before = await look()
        await upgrade_test_database(db_engine, "0007")
        again = await look()
    finally:
        await upgrade_test_database(db_engine)

    # Same tables, same triggers, same constraints by name ...
    assert (
        before[0]
        == after[0]
        == {"alembic_version", *APP_TABLES}
        - {
            "findings",
            "tool_calls",
            "generated_tests",
            "sandbox_executions",
            "pull_requests",
            "review_runs",
            "consent_text_activations",
            *BUDGET_TABLES,
        }
    )
    assert before[2] == after[2]
    assert set(before[1]) == set(after[1])
    # ... and one of them reads differently: a suspension is a reason now.
    changed = {name for name in after[1] if before[1][name] != after[1][name]}
    assert changed == {"ck_repo_consents_revoke_reason_known"}
    assert (
        "installation_suspended"
        not in before[1]["ck_repo_consents_revoke_reason_known"]
    )
    assert "installation_suspended" in after[1]["ck_repo_consents_revoke_reason_known"]
    assert again == after


@pytest.mark.parametrize(
    "script", ["0006_repo_consents.py", "0007_consent_ends_on_suspension.py"]
)
def test_the_migrations_write_no_row_and_read_no_setting(script: str) -> None:
    migration = _source(f"migrations/versions/{script}")

    assert "INSERT" not in migration.upper().replace("INSERTED", "")
    assert "bulk_insert" not in migration
    assert "get_settings" not in migration and "os.environ" not in migration
    # The model is not imported: a migration describes the schema as it
    # was on its day, whatever the models say later.
    assert "from app" not in migration and "import app" not in migration


# --- One definition, one writer -------------------------------------------------------


def test_only_the_consent_module_touches_the_table() -> None:
    users = [
        module
        for module in _modules_mentioning("RepoConsent")
        if not module.startswith("migrations/")
    ]

    # The model, its export, and ONE data-access module. No service, no
    # route and no job builds its own query on consents.
    assert users == [
        "models/__init__.py",
        "models/repo_consent.py",
        CONSENTS,
    ]
    # The table's name appears where the table is made, and nowhere in a
    # hand-written statement.
    assert _modules_mentioning("repo_consents") == [
        "migrations/versions/0006_repo_consents.py",
        "migrations/versions/0007_consent_ends_on_suspension.py",
        # The two triggers that tie the reviews switch to the consent.
        "migrations/versions/0008_reviews_need_consent.py",
        # The trigger that refuses a consent for a text not in force.
        "migrations/versions/0010_authorization_at_receipt.py",
        "models/repo_consent.py",
        CONSENTS,
    ]


def test_what_counts_as_consent_is_decided_in_one_query() -> None:
    assert _modules_mentioning("active_consents(") == [CONSENTS]
    query = _function(CONSENTS, "active_consents")
    for condition in (
        "RepoConsent.revoked_at.is_(None)",
        "RepoConsent.consent_text_version == current_version",
        "is_in_force(current_version)",
        "RepoConsent.granted_at > Repository.agreements_void_until",
        "RepoConsent.installation_id == Repository.installation_id",
        "Repository.removed_at.is_(None)",
        "Installation.uninstalled_at.is_(None)",
        "Installation.suspended_at.is_(None)",
    ):
        assert condition in query, condition
    # The question for an event that waited adds two conditions to it, and
    # only adds: it is the consent of the snapshot, and older than the
    # event. Strictly.
    inside = _function(CONSENTS, "repositories_with_consent")
    assert "active_consents(current_version)" in inside
    assert (
        "if granted_before is not None:\n"
        "        found = found.where(RepoConsent.granted_at < granted_before)"
    ) in inside
    assert (
        "if consent_id is not None:\n"
        "        found = found.where(RepoConsent.id == consent_id)"
    ) in inside
    assert inside.count(".where(") == 2
    # The snapshot itself asks the same question.
    assert "active_consents(current_version)" in _function(
        CONSENTS, "consent_at_receipt"
    )
    # Both ways of asking are built on it.
    for asker in ("active_consent_for_grant", "active_consent_for_repository"):
        assert "active_consents(current_version)" in _function(CONSENTS, asker)
    # ... and so is the answer after giving consent.
    assert "active_consent_for_grant(" in _function(CONSENTS, "record_consent")


def test_giving_consent_checks_locks_reads_compares_then_writes() -> None:
    record = _function(CONSENTS, "record_consent")

    order = [
        record.index("_require_admin_grant(session, ctx)"),
        # GitHub's answer: this user's, and young enough.
        record.index("_require_proof(grant, proof, now)"),
        # The turn among people, then the rows the events change.
        record.index("_take_turns(session, grant.repository_id)"),
        record.index("skip_locked=True"),
        record.index("_place(grant)"),
        # The answer is about what the database shows NOW ...
        record.index("_require_same_place(checked, access)"),
        # ... and nothing ended since GitHub was asked.
        record.index("RepoConsent.revoked_at >= checked.asked_at"),
        record.index("update(RepoConsent)"),
        record.index("insert(RepoConsent)"),
    ]
    assert order == sorted(order)
    assert "effective_rows(grant.user_id, grant.fresh_after)" in _function(
        CONSENTS, "_place"
    )
    # A consent that was replaced by a newer one is not an ending.
    assert "RepoConsent.revoke_reason != 'superseded'" in record
    # Shared, never waiting, on the repository AND its installation.
    assert "read=True" in record
    assert "of=[Repository, Installation]" in record
    assert "ConsentBusyError" in record
    # Who consents and under which installation comes from the access row.
    assert "installation_id=access.installation_id" in record
    assert "granted_by_user_id=grant.user_id" in record
    assert "granted_by_github_user_id=access.github_user_id" in record


@pytest.mark.parametrize(
    "name",
    [
        "record_consent",
        "withdraw_consent",
        "withdraw_consent_unverified",
        "consent_target",
    ],
)
def test_a_person_acts_with_an_admin_grant(name: str) -> None:
    function = ast.parse(_function(CONSENTS, name)).body[0]
    assert isinstance(function, ast.AsyncFunctionDef)
    first = function.body[1] if ast.get_docstring(function) else function.body[0]

    assert ast.unparse(first) == "grant = _require_admin_grant(session, ctx)"
    check = _function(CONSENTS, "_require_admin_grant")
    assert "require_grant(session, ctx)" in check
    # Roles are compared in one place (app.auth.permissions).
    assert "allows(grant.permission, Permission.ADMIN)" in check


def test_the_data_layer_never_commits_and_never_reads_the_clock() -> None:
    source = _source(CONSENTS)

    for word in ("commit(", "rollback(", "begin(", "utc_now", "datetime.now"):
        assert word not in source, word


# --- Installation events --------------------------------------------------------------


_HANDLERS = ["on_installation", "on_installation_repositories"]


@pytest.mark.parametrize("handler", _HANDLERS)
def test_every_installation_event_ends_the_consents_it_made_invalid(
    handler: str,
) -> None:
    body = _function(EVENTS, handler)

    # After the repositories were changed and the access rows deleted ...
    order = [
        body.index("lock_installation(session, WEBHOOK"),
        body.index("delete_installation_access("),
        body.index("_end_consents(session, row, now)"),
        body.index("_log_result("),
    ]
    assert order == sorted(order)
    assert body.count("_end_consents(") == 1
    # ... and counted in the log line, as a number.
    assert "consents_ended" in body


def test_events_end_consents_and_do_nothing_else_to_them() -> None:
    events = _source(EVENTS)

    # Three calls into the data layer, all of which only end consents;
    # the service writes no consent itself.
    assert events.count(" consents.") == 3
    assert "consents.end_invalid_consents(session, WEBHOOK, row.id, now=now)" in events
    assert "consents.end_consents_given_until(" in events
    assert "consents.end_consents_of_repositories_seen_elsewhere(" in events
    for word in ("record_consent", "withdraw_consent", "RepoConsent"):
        assert word not in events, word
    # Everything that ends a consent for good is in the one sweep:
    # uninstall, suspension, transfer and removal.
    sweep = _function(CONSENTS, "end_invalid_consents")
    for word in ("uninstalled_at", "suspended_at", "removed_at"):
        assert word in sweep, word
    assert "Repository.installation_id != RepoConsent.installation_id" in sweep
    # And a return, whether or not the removal before it was ever seen.
    # Our own clock on both sides, GitHub's clock on neither.
    assert "RepoConsent.granted_at <= Repository.agreements_void_until" in sweep
    assert "github_at" not in sweep


def test_a_late_suspension_is_looked_for_after_every_suspend_event() -> None:
    handler = _function(EVENTS, "on_installation")
    ends = "_end_what_was_agreed_before_a_suspension_ended"
    late = _function(EVENTS, ends)

    # After the sweep. For a "suspend" whatever became of the event, and for
    # an "unsuspend" that was applied: it proves the suspension as well.
    assert handler.index("_end_consents(session, row, now)") < handler.index(f"{ends}(")
    assert (
        "if action == 'suspend' or (action == 'unsuspend' and "
        "result is SyncResult.APPLIED):"
    ) in handler
    # It ends what was agreed before the newest of them was RECEIVED: our
    # own clock on both sides, GitHub's clock on neither.
    assert late.count("newest.received_at") == 2
    assert "github_at" not in late


def test_news_about_another_installation_is_looked_at_whatever_became_of_it() -> None:
    late = _function(EVENTS, "_end_what_was_agreed_elsewhere")
    ends = _function(CONSENTS, "end_consents_of_repositories_seen_elsewhere")

    # Both events that give repositories to an installation, after the sweep.
    for name, given in (
        ("on_installation", "event.repositories"),
        (
            "on_installation_repositories",
            "event.repositories_added + event.repositories_removed",
        ),
    ):
        handler = _function(EVENTS, name)
        call = f"_end_what_was_agreed_elsewhere(session, row, {given}, envelope, now)"
        assert handler.index("_end_consents(session, row, now)") < handler.index(call)
    assert "seen_at=envelope.received_at" in late
    assert "RepoConsent.granted_at <= seen_at" in ends
    assert "Repository.installation_id != installation_id" in ends


def test_nothing_un_revokes() -> None:
    # No statement anywhere sets `revoked_at` back to nothing; the trigger
    # of migration 0006 refuses it as well.
    for path in SOURCE_DIR.rglob("*.py"):
        compact = "".join(path.read_text(encoding="utf-8").split())
        assert "revoked_at=None" not in compact, path.name
    trigger = _source("migrations/versions/0006_repo_consents.py")
    assert "a revoked consent cannot be changed" in trigger
    assert "a consent record is never deleted" in trigger
    assert "only a revocation can be recorded" in trigger


# --- Giving and withdrawing (Phase 3.2) ---------------------------------------------

SERVICE = "services/consents.py"
CHECK = "services/admin_check.py"


def _method(relative: str, name: str) -> ast.AsyncFunctionDef:
    for node in ast.walk(ast.parse(_source(relative))):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{relative}: no method {name}")


def test_the_consent_routes_are_these_five() -> None:
    routes = [
        (sorted(route.methods or ()), route.path)
        for route in consent_routes.router.routes
        if isinstance(route, APIRoute)
    ]
    assert len(routes) == len(consent_routes.router.routes)

    assert routes == [
        (["GET"], "/consent-text"),
        (["GET"], "/repos/{repo_id}/consent"),
        (["POST"], "/repos/{repo_id}/consent"),
        (["DELETE"], "/repos/{repo_id}/consent"),
        (["PUT"], "/repos/{repo_id}/reviews"),
    ]
    # The routes pass on; they decide nothing and know no permission.
    source = _source("api/routes/consent.py")
    for forbidden in ("Permission", "is_admin", "app.repositories", "app.github"):
        assert forbidden not in source, forbidden


def test_only_the_consent_service_gives_or_withdraws() -> None:
    callers = sorted(
        {
            module
            for word in ("record_consent", "withdraw_consent")
            for module in _modules_mentioning(word)
            if module != CONSENTS
        }
    )

    assert callers == [SERVICE]
    service = _source(SERVICE)
    assert service.count("consents.record_consent(") == 1
    assert service.count("consents.withdraw_consent(") == 1
    assert service.count("consents.withdraw_consent_unverified(") == 1


def test_consent_is_never_given_without_githubs_yes() -> None:
    give = ast.unparse(_method(SERVICE, "give"))

    # No yes, no proof -> the request ends before anything is written.
    refused = give.index(
        "if check.verdict is not Verdict.ADMIN or check.proof is None:"
    )
    assert give.index("self._ask_github(") < refused < give.index("record_consent(")
    assert "raise self._refusal(check)" in give
    assert "proof=check.proof" in give
    # There is no second way: giving knows no fallback.
    assert "unverified" not in give
    assert "UNAVAILABLE" not in give
    # And the data layer takes no consent without a proof at all.
    record = _function(CONSENTS, "record_consent")
    assert "proof: LiveAdminProof" in record
    assert "proof: LiveAdminProof |" not in record


def test_the_fallback_is_for_withdrawing_when_github_is_silent_and_nothing_else() -> (
    None
):
    withdraw = ast.unparse(_method(SERVICE, "withdraw"))

    # Anything but "yes" or "could not answer" ends the request.
    gate = "if not confirmed and check.verdict is not Verdict.UNAVAILABLE:"
    assert withdraw.index(gate) < withdraw.index("withdraw_consent_unverified(")
    assert "confirmed = check.verdict is Verdict.ADMIN and check.proof is not None" in (
        withdraw
    )
    # GitHub's no is the same answer as a repository that does not exist.
    refusal = _function(SERVICE, "_refusal")
    assert "if check.verdict is Verdict.DENIED:" in refusal
    assert "return NotFoundError()" in refusal

    # "Could not answer" is said in ONE place, and only where GitHub's
    # client reported exactly that.
    tree = ast.parse(_source(CHECK))
    assert _source(CHECK).count("Verdict.UNAVAILABLE") == 2
    assert _function(CHECK, "_unavailable").count("Verdict.UNAVAILABLE") == 2
    handlers = [node for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler)]
    calls = 0
    for handler in handlers:
        inside = ast.unparse(handler)
        if "_unavailable(" not in inside:
            continue
        calls += inside.count("_unavailable(")
        assert handler.type is not None
        assert ast.unparse(handler.type) == "GitHubUnavailableError"
    assert calls == 2
    assert _source(CHECK).count("_unavailable(") == calls + 1  # + its definition


def test_an_unverified_withdrawal_cannot_happen_off_the_record() -> None:
    unverified = _function(CONSENTS, "withdraw_consent_unverified")

    # The function that withdraws without GitHub's word writes the audit
    # row itself, in the caller's transaction.
    assert unverified.index("_end_by_user(") < unverified.index(
        "audit_log.add_repository_entry("
    )
    assert "if ended:" in unverified
    assert "commit" not in unverified
    # Its reasons are exactly the two words the live check uses for
    # "GitHub could not answer", each with a fixed name for the record.
    assert set(consents.UNVERIFIED_WITHDRAWALS) == {
        "github_unavailable",
        "github_rate_limited",
    }
    for reason, action in consents.UNVERIFIED_WITHDRAWALS.items():
        assert f"'{reason}'" in _function(CHECK, "_unavailable")
        assert re.fullmatch(ACTION_PATTERN, action), action
        assert action == f"consent.withdraw_unverified.{reason}"
        assert len(action) <= 64
    # The actor and the repository of the row come from the grant.
    entry = _function("repositories/audit_log.py", "add_repository_entry")
    assert "actor_user_id=grant.user_id" in entry
    assert "target_id=grant.repository_id" in entry
    assert "User.id == grant.user_id" in entry


@pytest.mark.parametrize(
    ("relative", "method", "question"),
    [
        (SERVICE, "give", "_ask_github("),
        (SERVICE, "withdraw", "_ask_github("),
        (CHECK, "_ask", "find_installation_repository("),
        (CHECK, "_ask", "access_token_for("),
    ],
)
def test_github_is_asked_while_no_transaction_is_open(
    relative: str, method: str, question: str
) -> None:
    function = _method(relative, method)

    assert question in ast.unparse(function)
    for block in ast.walk(function):
        if isinstance(block, ast.AsyncWith):
            # A lock held across a request to GitHub would be held for as
            # long as GitHub takes to answer.
            assert question not in ast.unparse(block), ast.unparse(block.items[0])


def test_the_stored_permission_is_checked_before_and_after_github() -> None:
    for name in ("give", "withdraw"):
        method = ast.unparse(_method(SERVICE, name))
        before = method.index("self._target(user, repository_id)")
        asked = method.index("self._ask_github(")
        after = method.index("require_repo_access(")
        assert before < asked < after, name
        assert "Permission.ADMIN" in method[after:], name
    # "Before" is the same check, in its own transaction.
    target = ast.unparse(_method(SERVICE, "_target"))
    assert "Permission.ADMIN" in target
    assert target.index("require_repo_access(") < target.index("consent_target(")


def test_githubs_no_removes_the_stored_row_it_contradicts() -> None:
    verify = ast.unparse(_method(CHECK, "verify"))

    assert "if check.verdict is Verdict.DENIED:" in verify
    assert "await self._forget_stored_access(user, repository_id)" in verify
    forget = ast.unparse(_method(CHECK, "_forget_stored_access"))
    assert "delete_repository_access(session, CHECK, user.user_id" in forget
    assert "request_access_sync(session, CHECK, user.github_user_id" in forget


def test_the_version_is_compared_exactly() -> None:
    give = ast.unparse(_method(SERVICE, "give"))

    assert "if accepted_version != self._texts.current_version:" in give
    assert "raise ConsentTextMismatchError()" in give
    # What is recorded is the service's own version, never the request's.
    assert "version=self._texts.current_version" in give
    for loose in (".strip()", ".lower()", ".casefold()", "startswith"):
        assert loose not in give, loose


def test_consent_switches_nothing_on() -> None:
    # A consent row is a fact about what was agreed. It does not set
    # `reviews_enabled` (Phase 3.3 decides that, and needs both).
    source = _source(CONSENTS)

    assert "reviews_enabled" not in source
    assert "sandbox_approved" not in source
    assert set(Base.metadata.tables["repo_consents"].columns.keys()).isdisjoint(
        {"reviews_enabled", "enabled", "active"}
    )
