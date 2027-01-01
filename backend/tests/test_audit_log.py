"""The ``audit_log`` table: rows are added and read, never changed."""

import dataclasses
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.permissions import Permission
from app.models import AuditLog
from app.repositories import audit_log
from app.repositories.context import (
    AdminContext,
    StaleGrantError,
    SystemContext,
    UserContext,
    issue_admin_context,
)
from app.services.sessions import SignedInUser
from support.accounts import SessionFactory
from support.authz import ALICE_GITHUB_ID, BOB_GITHUB_ID, TwoTenants, two_tenants
from support.budget import BUDGET_TABLES
from support.database import (
    APP_TABLES,
    downgrade_test_database,
    upgrade_test_database,
)

NOW = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)


def _admin(user_id: int = 3, github_user_id: int = 5) -> AdminContext:
    admin = issue_admin_context(
        user_id=user_id,
        github_user_id=github_user_id,
        admin_github_ids={github_user_id},
    )
    assert admin is not None
    return admin


ADMIN = _admin()


async def _add(factory: SessionFactory, ctx: Any = ADMIN, **changes: Any) -> int:
    values: dict[str, Any] = {
        "action": "admin.audit_log.read",
        "method": "GET",
        "route": "/api/v1/admin/audit-log",
        "request_id": "request-0001",
        "now": NOW,
        **changes,
    }
    async with factory() as session, session.begin():
        return await audit_log.add_entry(session, ctx, **values)


async def _list(factory: SessionFactory, **kwargs: Any) -> list[audit_log.AuditEntry]:
    async with factory() as session, session.begin():
        return await audit_log.list_entries(session, ADMIN, **{"limit": 100, **kwargs})


# --- Adding and reading ---------------------------------------------------------


async def test_an_entry_says_who_did_what_when(session_factory: SessionFactory) -> None:
    entry_id = await _add(session_factory)

    (entry,) = await _list(session_factory)
    assert entry == audit_log.AuditEntry(
        id=entry_id,
        occurred_at=NOW,
        actor_user_id=3,
        actor_github_user_id=5,
        action="admin.audit_log.read",
        method="GET",
        route="/api/v1/admin/audit-log",
        target_type=None,
        target_id=None,
        request_id="request-0001",
        old_value=None,
        new_value=None,
    )


async def test_the_actor_is_the_admin_who_holds_the_context(
    session_factory: SessionFactory,
) -> None:
    # There is no argument for the actor: nobody can be recorded in
    # somebody else's name.
    await _add(session_factory, _admin(user_id=11, github_user_id=77))

    (entry,) = await _list(session_factory)
    assert (entry.actor_user_id, entry.actor_github_user_id) == (11, 77)
    with pytest.raises(TypeError):
        await _add(session_factory, actor_user_id=99)


async def test_an_entry_can_name_what_was_acted_on(
    session_factory: SessionFactory,
) -> None:
    await _add(
        session_factory,
        action="admin.repository.approve_sandbox",
        method="POST",
        target_type="repository",
        target_id=41,
    )

    (entry,) = await _list(session_factory)
    assert (entry.target_type, entry.target_id) == ("repository", 41)


async def test_entries_come_newest_first_in_pages(
    session_factory: SessionFactory,
) -> None:
    ids = [
        await _add(session_factory, request_id=f"request-{n:04d}", now=NOW)
        for n in range(5)
    ]

    first = await _list(session_factory, limit=2)
    second = await _list(session_factory, limit=2, before_id=first[-1].id)
    rest = await _list(session_factory, limit=2, before_id=second[-1].id)

    assert [e.id for e in first] == ids[:2:-1][:2] == [ids[4], ids[3]]
    assert [e.id for e in second] == [ids[2], ids[1]]
    assert [e.id for e in rest] == [ids[0]]


async def test_only_the_changes_in_pages(session_factory: SessionFactory) -> None:
    changes = []
    for new_value in ("on", "off", "on"):
        await _add(session_factory)
        changes.append(
            await _add(
                session_factory,
                action="admin.ai_switch.changed",
                method="PUT",
                old_value="on",
                new_value=new_value,
            )
        )
        await _add(session_factory)

    first = await _list(session_factory, limit=2, changes_only=True)
    rest = await _list(
        session_factory, limit=2, changes_only=True, before_id=first[-1].id
    )

    assert [e.id for e in first + rest] == changes[::-1]
    assert len(await _list(session_factory)) == 9


@pytest.mark.parametrize("limit", [0, -1, 102, True, None, "5"])
async def test_a_page_size_out_of_range_is_refused(
    session_factory: SessionFactory, limit: object
) -> None:
    with pytest.raises(ValueError, match="limit"):
        await _list(session_factory, limit=limit)


# --- Only with the proof of the admin check ---------------------------------------


@pytest.mark.parametrize(
    "ctx",
    [
        None,
        SystemContext("audit_tests"),
        UserContext(3),
        "admin",
        3,
        object(),
        AdminContext,
    ],
)
async def test_neither_function_runs_without_an_admin_context(ctx: object) -> None:
    # `None` as the session: the refusal comes before the database is used.
    with pytest.raises(TypeError, match="AdminContext"):
        await audit_log.add_entry(
            None,  # type: ignore[arg-type]
            ctx,  # type: ignore[arg-type]
            action="admin.audit_log.read",
            method="GET",
            route="/x",
            request_id="r",
            now=NOW,
        )
    with pytest.raises(TypeError, match="AdminContext"):
        await audit_log.list_entries(None, ctx, limit=10)  # type: ignore[arg-type]


def test_there_is_no_function_that_changes_or_deletes() -> None:
    public = sorted(
        name
        for name, value in vars(audit_log).items()
        if callable(value)
        and not name.startswith("_")
        and getattr(value, "__module__", "") == audit_log.__name__
        and not dataclasses.is_dataclass(value)
    )

    # Two ways to add a row, one to read. None to change or delete.
    assert public == ["add_entry", "add_repository_entry", "list_entries"]


# --- What the database refuses --------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_log SET action = 'admin.nothing.happened'",
        "UPDATE audit_log SET actor_user_id = 999",
        "UPDATE audit_log SET occurred_at = now()",
        "UPDATE audit_log SET request_id = request_id",
        "DELETE FROM audit_log",
        "DELETE FROM audit_log WHERE id = (SELECT max(id) FROM audit_log)",
    ],
)
async def test_the_database_refuses_to_change_or_delete_a_row(
    session_factory: SessionFactory, statement: str
) -> None:
    await _add(session_factory)

    async with session_factory() as session:
        with pytest.raises(DBAPIError, match="append-only"):
            async with session.begin():
                await session.execute(text(statement))

    # Still there, unchanged.
    (entry,) = await _list(session_factory)
    assert entry.action == "admin.audit_log.read"
    assert entry.actor_user_id == 3


async def test_the_refusal_does_not_depend_on_who_asks(
    committing_sessions: SessionFactory,
) -> None:
    # Through the ORM as well, in a session that really commits.
    await _add(committing_sessions)

    async with committing_sessions() as session:
        with pytest.raises(DBAPIError, match="append-only"):
            async with session.begin():
                row = (await session.execute(text("SELECT id FROM audit_log"))).one()
                loaded = await session.get(AuditLog, row.id)
                assert loaded is not None
                await session.delete(loaded)

    assert len(await _list(committing_sessions)) == 1


@pytest.mark.parametrize(
    "action",
    [
        "",
        "admin",
        "Admin.audit_log.read",
        "admin.audit log.read",
        "admin..read",
        ".admin.read",
        "admin.read.",
        "admin.audit-log.read",
        "admin.1st.read",
        "admin.read; DROP TABLE users",
    ],
)
async def test_an_action_must_be_a_fixed_dotted_name(
    session_factory: SessionFactory, action: str
) -> None:
    with pytest.raises(IntegrityError, match="action_is_a_fixed_name"):
        await _add(session_factory, action=action)


@pytest.mark.parametrize(
    "target",
    [
        {"target_type": "repository", "target_id": None},
        {"target_type": None, "target_id": 41},
    ],
)
async def test_a_target_is_named_completely_or_not_at_all(
    session_factory: SessionFactory, target: dict[str, Any]
) -> None:
    with pytest.raises(IntegrityError, match="target_is_complete"):
        await _add(session_factory, **target)


@pytest.mark.parametrize(
    "changes",
    [
        {"action": "admin." + "a" * 60},
        {"method": "PROPFINDX"},
        {"route": "/" + "r" * 200},
        {"request_id": "i" * 65},
        {"target_type": "t" * 33, "target_id": 1},
    ],
    ids=["action", "method", "route", "request_id", "target_type"],
)
async def test_values_longer_than_their_column_are_refused(
    session_factory: SessionFactory, changes: dict[str, Any]
) -> None:
    with pytest.raises(DBAPIError):
        await _add(session_factory, **changes)


async def test_entries_point_at_nothing_so_they_outlive_everything(
    session_factory: SessionFactory,
) -> None:
    assert not AuditLog.__table__.foreign_keys
    # The actor does not even have to exist as a user (any more).
    await _add(session_factory, _admin(user_id=424242, github_user_id=8))

    (entry,) = await _list(session_factory)
    assert entry.actor_user_id == 424242


async def test_times_keep_their_time_zone(session_factory: SessionFactory) -> None:
    await _add(session_factory, now=NOW + timedelta(hours=3, minutes=30))

    (entry,) = await _list(session_factory)
    assert entry.occurred_at == NOW + timedelta(hours=3, minutes=30)
    assert entry.occurred_at.utcoffset() == timedelta(0)


# --- The migration --------------------------------------------------------------


async def test_fifth_migration_adds_and_removes_only_the_audit_log(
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

    await downgrade_test_database(db_engine, "0004")
    try:
        tables, triggers, functions = await look()
        # Without what this migration and the later ones add.
        later = {"audit_log", "repo_consents", "review_runs", "pull_requests"}
        later |= {"consent_text_activations", "findings", "tool_calls"}
        later |= {"generated_tests", "sandbox_executions"}
        later |= BUDGET_TABLES
        assert tables == {"alembic_version", *APP_TABLES} - later
        # Nothing is left behind: no trigger and no function either.
        assert triggers == []
        assert functions == []
    finally:
        await upgrade_test_database(db_engine)

    tables, triggers, functions = await look()
    assert tables == {"alembic_version", *APP_TABLES}
    # Its own, the one of the consent table (migration 0006), and the two
    # that tie the reviews switch to the consent (migration 0008).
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
        columns, indexes, keys = await connection.run_sync(
            lambda sync: (
                {c["name"] for c in inspect(sync).get_columns("audit_log")},
                {i["name"] for i in inspect(sync).get_indexes("audit_log")},
                inspect(sync).get_foreign_keys("audit_log"),
            )
        )
    assert columns == {
        "id",
        "occurred_at",
        "actor_user_id",
        "actor_github_user_id",
        "action",
        "method",
        "route",
        "target_type",
        "target_id",
        "request_id",
        "old_value",
        "new_value",
    }
    assert indexes == {"ix_audit_log_actor_user_id"}
    assert keys == []


async def test_the_trigger_fires_for_every_row_before_the_change(
    db_engine: AsyncEngine, db_schema: None
) -> None:
    async with db_engine.connect() as connection:
        row = (
            await connection.execute(
                text(
                    "SELECT pg_get_triggerdef(oid) AS definition FROM pg_trigger "
                    "WHERE tgname = 'audit_log_append_only'"
                )
            )
        ).one()

    definition = row.definition
    assert "BEFORE DELETE OR UPDATE ON" in definition
    assert "FOR EACH ROW" in definition
    assert "audit_log_refuse_change()" in definition


def test_no_column_could_hold_a_name_a_token_or_a_body() -> None:
    columns = {column.name: column for column in AuditLog.__table__.columns}

    assert set(columns) == {
        "id",
        "occurred_at",
        "actor_user_id",
        "actor_github_user_id",
        "action",
        "method",
        "route",
        "target_type",
        "target_id",
        "request_id",
        "old_value",
        "new_value",
    }
    # No free text: every string column is short and has a fixed meaning.
    lengths = {
        name: column.type.length
        for name, column in columns.items()
        if hasattr(column.type, "length")
    }
    assert lengths == {
        "action": 64,
        "method": 8,
        "route": 200,
        "target_type": 32,
        "request_id": 64,
        # Only on, off, amounts and quotas: a CHECK (see test_admin_actions).
        "old_value": 64,
        "new_value": 64,
    }


# --- What a repository's administrator did -----------------------------------------
#
# The one entry that is not written by an administrator of CodeSage: a
# repository's own administrator withdrew consent while GitHub could not
# confirm the permission. It is written with the RepoGrant of that
# request, so it can only name the grant's user and the grant's repository.

REPOSITORY_ACTION = "consent.withdraw_unverified.github_unavailable"
REPOSITORY_ROUTE = "/api/v1/repos/{repo_id}/consent"


async def _add_for_repository(
    t: TwoTenants,
    user: SignedInUser,
    repository_id: int,
    needed: Permission = Permission.ADMIN,
    **changes: Any,
) -> int:
    values: dict[str, Any] = {
        "action": REPOSITORY_ACTION,
        "method": "DELETE",
        "route": REPOSITORY_ROUTE,
        "request_id": "request-0002",
        "now": NOW,
        **changes,
    }
    async with t.world.factory() as session, session.begin():
        grant = await t.world.authorizer().require_repo_access(
            session, user, repository_id, needed
        )
        return await audit_log.add_repository_entry(session, grant, **values)


async def test_a_repository_entry_names_the_grants_user_and_repository(
    session_factory: SessionFactory,
) -> None:
    t = await two_tenants(session_factory)

    entry_id = await _add_for_repository(t, t.alice, t.repo_a)

    (entry,) = await _list(session_factory)
    assert entry == audit_log.AuditEntry(
        id=entry_id,
        occurred_at=NOW,
        actor_user_id=t.alice.user_id,
        actor_github_user_id=ALICE_GITHUB_ID,
        action=REPOSITORY_ACTION,
        method="DELETE",
        route=REPOSITORY_ROUTE,
        target_type="repository",
        target_id=t.repo_a,
        request_id="request-0002",
        old_value=None,
        new_value=None,
    )
    assert ALICE_GITHUB_ID != BOB_GITHUB_ID


async def test_a_repository_entry_takes_nothing_about_who_or_what_from_the_caller(
    session_factory: SessionFactory,
) -> None:
    t = await two_tenants(session_factory)

    for forged in (
        {"actor_user_id": t.bob.user_id},
        {"actor_github_user_id": BOB_GITHUB_ID},
        {"target_id": t.repo_c},
        {"target_type": "installation"},
        {"actor": t.bob.user_id},
        {"repository": t.repo_c},
    ):
        with pytest.raises(TypeError, match="unexpected keyword argument"):
            await _add_for_repository(t, t.alice, t.repo_a, **forged)

    assert await _list(session_factory) == []


async def test_a_repository_entry_needs_a_grant_with_admin(
    session_factory: SessionFactory,
) -> None:
    t = await two_tenants(session_factory)

    # Alice reads 702 and Bob writes 703: no record in their name.
    with pytest.raises(TypeError, match="needs a grant with admin"):
        await _add_for_repository(t, t.alice, t.repo_b, Permission.READ)
    with pytest.raises(TypeError, match="needs a grant with admin"):
        await _add_for_repository(t, t.bob, t.repo_c, Permission.WRITE)

    assert await _list(session_factory) == []


async def test_one_action_needs_only_a_grant_with_write(
    session_factory: SessionFactory,
) -> None:
    t = await two_tenants(session_factory)
    rerun = audit_log.RERUN_ACTION

    with pytest.raises(TypeError, match="needs a grant with write"):
        await _add_for_repository(t, t.alice, t.repo_b, Permission.READ, action=rerun)
    await _add_for_repository(t, t.bob, t.repo_c, Permission.WRITE, action=rerun)

    (entry,) = await _list(session_factory)
    assert (entry.action, entry.target_id) == (rerun, t.repo_c)
    assert entry.actor_user_id == t.bob.user_id


async def test_every_other_action_still_needs_admin(
    session_factory: SessionFactory,
) -> None:
    t = await two_tenants(session_factory)
    source = Path(audit_log.__file__).parents[1]
    named = {
        found
        for path in source.rglob("*.py")
        for found in re.findall(
            r'"((?:admin|repository)\.[a-z_]+\.[a-z_]+)"',
            path.read_text(encoding="utf-8"),
        )
    }
    assert audit_log.RERUN_ACTION in named
    others = named - {audit_log.RERUN_ACTION} | {REPOSITORY_ACTION, "", "unknown"}
    assert len(others) > 10

    for action in sorted(others):
        with pytest.raises(TypeError, match="needs a grant with admin"):
            await _add_for_repository(
                t, t.bob, t.repo_c, Permission.WRITE, action=action
            )

    assert await _list(session_factory) == []


@pytest.mark.parametrize(
    "ctx",
    [None, 7, "grant", UserContext(7), SystemContext("audit_tests"), ADMIN],
    ids=["nothing", "number", "text", "user", "system", "codesage admin"],
)
async def test_a_repository_entry_is_written_with_nothing_but_a_grant(
    session_factory: SessionFactory, ctx: object
) -> None:
    # Not even with the context of an administrator of CodeSage: that one
    # names no repository the request was authorized for.
    async with session_factory() as session, session.begin():
        with pytest.raises(TypeError, match="a RepoGrant is required"):
            await audit_log.add_repository_entry(
                session,
                ctx,  # type: ignore[arg-type]
                action=REPOSITORY_ACTION,
                method="DELETE",
                route=REPOSITORY_ROUTE,
                request_id="request-0002",
                now=NOW,
            )

    assert await _list(session_factory) == []


async def test_a_grant_of_an_earlier_transaction_writes_no_entry(
    session_factory: SessionFactory,
) -> None:
    t = await two_tenants(session_factory)
    async with session_factory() as session:
        async with session.begin():
            grant = await t.world.authorizer().require_repo_access(
                session, t.alice, t.repo_a, Permission.ADMIN
            )
        async with session.begin():
            with pytest.raises(StaleGrantError):
                await audit_log.add_repository_entry(
                    session,
                    grant,
                    action=REPOSITORY_ACTION,
                    method="DELETE",
                    route=REPOSITORY_ROUTE,
                    request_id="request-0002",
                    now=NOW,
                )

    assert await _list(session_factory) == []


async def test_a_repository_entry_obeys_the_same_rules_of_the_table(
    session_factory: SessionFactory,
) -> None:
    t = await two_tenants(session_factory)

    with pytest.raises(IntegrityError, match="action_is_a_fixed_name"):
        await _add_for_repository(t, t.alice, t.repo_a, action="Consent Withdrawn!")
    with pytest.raises(DBAPIError):
        await _add_for_repository(t, t.alice, t.repo_a, request_id="x" * 65)

    assert await _list(session_factory) == []


async def test_a_repository_entry_is_stored_or_dropped_with_its_transaction(
    session_factory: SessionFactory,
) -> None:
    t = await two_tenants(session_factory)

    class Boom(Exception):
        pass

    with pytest.raises(Boom):
        async with t.world.factory() as session, session.begin():
            grant = await t.world.authorizer().require_repo_access(
                session, t.alice, t.repo_a, Permission.ADMIN
            )
            await audit_log.add_repository_entry(
                session,
                grant,
                action=REPOSITORY_ACTION,
                method="DELETE",
                route=REPOSITORY_ROUTE,
                request_id="request-0002",
                now=NOW,
            )
            # What the entry records fails afterwards.
            raise Boom

    assert await _list(session_factory) == []
