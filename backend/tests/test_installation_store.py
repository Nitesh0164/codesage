"""The data-access functions that the service tests do not reach directly:
who may call them, the database's own rules, and the synthetic cleanup."""

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.repositories import installations as store
from app.repositories.context import SystemContext
from app.repositories.installations import (
    EventClock,
    InstallationSnapshot,
    RepositorySnapshot,
    SyntheticCleanupRefusedError,
)
from app.services.synthetic import (
    SYNTHETIC_ACCOUNT_ID,
    SYNTHETIC_ACCOUNT_LOGIN,
    SYNTHETIC_INSTALLATION_ID,
    SYNTHETIC_REPOSITORY_IDS,
    SyntheticDelivery,
    SyntheticRecords,
)
from support import deliveries
from support.installations import (
    ACCOUNT_ID,
    INSTALLATION_ID,
    REPO_A,
    REPO_B,
    SessionFactory,
    at,
    installation_row,
    repository_rows,
    switch_on,
)

TEST = SystemContext("test")
SYNTHETIC_A, SYNTHETIC_B, SYNTHETIC_C = SYNTHETIC_REPOSITORY_IDS


def _snapshot(
    installation_id: int = INSTALLATION_ID,
    account_id: int = ACCOUNT_ID,
    login: str = "someone",
) -> InstallationSnapshot:
    return InstallationSnapshot(
        github_installation_id=installation_id,
        account_id=account_id,
        account_login=login,
        account_type="User",
        repository_selection="selected",
        github_updated_at=at(1),
    )


async def _create(
    sessions: SessionFactory,
    snapshot: InstallationSnapshot,
    repository_ids: tuple[int, ...],
) -> None:
    async with sessions() as session, session.begin():
        row, _ = await store.lock_installation(session, TEST, snapshot)
        await store.apply_repository_access(
            session,
            TEST,
            row,
            [RepositorySnapshot(r, f"owner/{r}", True) for r in repository_ids],
            granted=True,
            clock=EventClock(at(1), at(1)),
            now=at(1),
        )


async def _create_synthetic(
    sessions: SessionFactory, repository_ids: tuple[int, ...]
) -> None:
    await _create(
        sessions,
        _snapshot(
            SYNTHETIC_INSTALLATION_ID, SYNTHETIC_ACCOUNT_ID, SYNTHETIC_ACCOUNT_LOGIN
        ),
        repository_ids,
    )


# --- Every query says on whose behalf it runs --------------------------------


@pytest.mark.parametrize("not_a_context", [None, "github_webhook", object()])
async def test_every_function_refuses_a_caller_without_a_context(
    session_factory: SessionFactory, not_a_context: Any
) -> None:
    await _create(session_factory, _snapshot(), (REPO_A,))
    row = await installation_row(session_factory)
    assert row is not None
    async with session_factory() as session:
        calls: list[Callable[[], Awaitable[Any]]] = [
            lambda: store.lock_installation(session, not_a_context, _snapshot()),
            lambda: store.apply_repository_access(
                session,
                not_a_context,
                row,
                [],
                granted=True,
                clock=EventClock(at(1), at(1)),
                now=at(1),
            ),
            lambda: store.remove_all_repositories(session, not_a_context, row, at(1)),
            lambda: store.get_installation(session, not_a_context, INSTALLATION_ID),
            lambda: store.list_repositories(session, not_a_context, row),
            lambda: store.delete_synthetic_records(
                session,
                not_a_context,
                github_installation_id=1,
                account_id=1,
                account_login="x",
                github_repository_ids=[],
            ),
        ]
        for call in calls:
            with pytest.raises(TypeError, match="SystemContext"):
                await call()


async def test_lock_reports_whether_the_row_is_new(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session, session.begin():
        first, created = await store.lock_installation(session, TEST, _snapshot())
        again, created_again = await store.lock_installation(
            session, TEST, _snapshot(login="renamed-later")
        )

    assert (created, created_again) == (True, False)
    assert first.id == again.id
    # Locking never overwrites what is stored.
    assert again.account_login == "someone"


async def test_a_locked_installation_makes_a_second_transaction_wait(
    committing_sessions: SessionFactory,
) -> None:
    # Two real connections. While the first transaction holds the row, the
    # second cannot take it. NOWAIT turns "would wait" into an error, so the
    # test does not hang: without the lock this statement would succeed.
    await _create(committing_sessions, _snapshot(), ())
    async with committing_sessions() as first, first.begin():
        await store.lock_installation(first, TEST, _snapshot())
        async with committing_sessions() as second:
            with pytest.raises(DBAPIError, match="could not obtain lock"):
                await second.execute(
                    text(
                        "SELECT id FROM installations "
                        "WHERE github_installation_id = :id FOR UPDATE NOWAIT"
                    ),
                    {"id": INSTALLATION_ID},
                )

    # Released with the end of the first transaction.
    async with committing_sessions() as third, third.begin():
        row, created = await store.lock_installation(third, TEST, _snapshot())
        assert (row.github_installation_id, created) == (INSTALLATION_ID, False)


async def test_reads_return_nothing_for_an_unknown_installation(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session:
        assert await store.get_installation(session, TEST, 123456) is None


# --- Rules the database enforces by itself -----------------------------------


async def test_database_defaults_keep_both_switches_off(
    session_factory: SessionFactory,
) -> None:
    await _create(session_factory, _snapshot(), ())
    row = await installation_row(session_factory)
    assert row is not None
    async with session_factory() as session, session.begin():
        # Plain SQL that does not mention the switches at all.
        await session.execute(
            text(
                "INSERT INTO repositories (github_repository_id, installation_id, "
                "full_name, private, access_github_at, access_received_at) "
                "VALUES (:id, :installation, 'owner/name', false, now(), now())"
            ),
            {"id": REPO_A, "installation": row.id},
        )

    stored = (await repository_rows(session_factory))[REPO_A]
    assert (stored.reviews_enabled, stored.sandbox_approved) == (False, False)


@pytest.mark.parametrize("switch", ["reviews_enabled", "sandbox_approved"])
async def test_database_refuses_a_removed_repository_with_a_switch_on(
    session_factory: SessionFactory, switch: str
) -> None:
    await _create(session_factory, _snapshot(), (REPO_A,))
    # On, the way the database allows it (reviews need a consent first).
    await switch_on(session_factory, REPO_A)
    async with session_factory() as session:
        with pytest.raises(IntegrityError, match="removed_has_nothing_enabled"):
            # The column name comes from the parametrize list above.
            await session.execute(
                text(
                    f"UPDATE repositories SET removed_at = now(), {switch} = true "  # noqa: S608
                    "WHERE github_repository_id = :id"
                ),
                {"id": REPO_A},
            )


async def test_database_refuses_an_unknown_repository_selection(
    session_factory: SessionFactory,
) -> None:
    await _create(session_factory, _snapshot(), ())
    async with session_factory() as session:
        with pytest.raises(IntegrityError, match="repository_selection_known"):
            await session.execute(
                text("UPDATE installations SET repository_selection = 'some'")
            )


async def test_database_refuses_to_delete_an_installation_with_repositories(
    session_factory: SessionFactory,
) -> None:
    await _create(session_factory, _snapshot(), (REPO_A,))
    async with session_factory() as session:
        with pytest.raises(IntegrityError, match="fk_repositories_installation_id"):
            await session.execute(text("DELETE FROM installations"))


async def test_database_refuses_a_second_row_for_the_same_github_id(
    session_factory: SessionFactory,
) -> None:
    await _create(session_factory, _snapshot(), ())
    async with session_factory() as session:
        with pytest.raises(IntegrityError, match="uq_installations"):
            await session.execute(
                text(
                    "INSERT INTO installations (github_installation_id, account_id, "
                    "account_login, account_type, repository_selection, "
                    "github_updated_at) VALUES (:id, 1, 'x', 'User', 'all', now())"
                ),
                {"id": INSTALLATION_ID},
            )


# --- Synthetic cleanup: exactly the test records, nothing else ---------------


async def test_cleanup_removes_the_synthetic_records_and_leaves_the_rest(
    session_factory: SessionFactory,
) -> None:
    await _create(session_factory, _snapshot(), (REPO_A, REPO_B))
    await _create_synthetic(session_factory, (SYNTHETIC_A, SYNTHETIC_B))
    records = SyntheticRecords(session_factory)

    removed = await records.remove()

    assert removed == (1, 2, 0)
    assert await records.state() is None
    assert await installation_row(session_factory) is not None
    assert set(await repository_rows(session_factory)) == {REPO_A, REPO_B}


async def test_cleanup_with_nothing_to_remove_removes_nothing(
    session_factory: SessionFactory,
) -> None:
    await _create(session_factory, _snapshot(), (REPO_A,))

    assert await SyntheticRecords(session_factory).remove() == (0, 0, 0)
    assert set(await repository_rows(session_factory)) == {REPO_A}


@pytest.mark.parametrize(
    ("account_id", "login"),
    [
        (SYNTHETIC_ACCOUNT_ID, "a-real-account"),
        (424242, SYNTHETIC_ACCOUNT_LOGIN),
    ],
)
async def test_cleanup_leaves_an_installation_that_only_shares_the_id(
    session_factory: SessionFactory, account_id: int, login: str
) -> None:
    # Same installation id, but not the synthetic account: not ours.
    await _create(
        session_factory,
        _snapshot(SYNTHETIC_INSTALLATION_ID, account_id, login),
        (SYNTHETIC_A,),
    )

    assert await SyntheticRecords(session_factory).remove() == (0, 0, 0)
    assert await installation_row(session_factory, SYNTHETIC_INSTALLATION_ID)
    assert set(await repository_rows(session_factory)) == {SYNTHETIC_A}


async def test_cleanup_deletes_nothing_if_an_unexpected_repository_is_attached(
    session_factory: SessionFactory,
) -> None:
    # A repository the check never creates hangs on the synthetic
    # installation. Then nothing is deleted, not even the synthetic rows.
    await _create_synthetic(session_factory, (SYNTHETIC_A, REPO_A))

    await deliveries.record(
        session_factory, "synthetic-delivery", installation_id=SYNTHETIC_INSTALLATION_ID
    )

    with pytest.raises(SyntheticCleanupRefusedError):
        await SyntheticRecords(session_factory).remove()

    assert await installation_row(session_factory, SYNTHETIC_INSTALLATION_ID)
    assert set(await repository_rows(session_factory)) == {SYNTHETIC_A, REPO_A}
    # One transaction: the delivery record was not deleted either.
    assert len(await deliveries.all_deliveries(session_factory)) == 1


async def test_cleanup_removes_the_delivery_records_of_the_synthetic_installation(
    session_factory: SessionFactory,
) -> None:
    await _create_synthetic(session_factory, (SYNTHETIC_A,))
    for name in ("synthetic-1", "synthetic-2"):
        await deliveries.record(
            session_factory, name, installation_id=SYNTHETIC_INSTALLATION_ID
        )
    await deliveries.record(session_factory, "real-1", installation_id=INSTALLATION_ID)
    await deliveries.record(session_factory, "real-2", installation_id=None)

    removed = await SyntheticRecords(session_factory).remove()

    assert removed == (1, 1, 2)
    left = [r.delivery_id for r in await deliveries.all_deliveries(session_factory)]
    assert left == ["real-1", "real-2"]


async def test_cleanup_removes_waiting_deliveries_even_without_an_installation_row(
    session_factory: SessionFactory,
) -> None:
    # The check was stopped before a worker processed its first event: no
    # installation exists yet, but a delivery waits that would create it.
    await deliveries.record(
        session_factory, "synthetic-1", installation_id=SYNTHETIC_INSTALLATION_ID
    )

    assert await SyntheticRecords(session_factory).remove() == (0, 0, 1)
    assert await deliveries.all_deliveries(session_factory) == []


async def test_records_report_where_a_delivery_stands(
    session_factory: SessionFactory,
) -> None:
    records = SyntheticRecords(session_factory)
    assert await records.delivery("synthetic-1") is None
    await deliveries.record(
        session_factory, "synthetic-1", installation_id=SYNTHETIC_INSTALLATION_ID
    )

    waiting = await records.delivery("synthetic-1")
    await deliveries.finish(session_factory, "synthetic-1", result="stale")
    done = await records.delivery("synthetic-1")

    assert waiting == SyntheticDelivery(status="queued", result=None, attempts=0)
    assert done == SyntheticDelivery(status="processed", result="stale", attempts=0)


async def test_cleanup_leaves_a_synthetic_id_under_another_installation(
    session_factory: SessionFactory,
) -> None:
    # The repository id is one of ours, the installation is not.
    await _create(session_factory, _snapshot(), (SYNTHETIC_C,))
    await _create_synthetic(session_factory, (SYNTHETIC_A,))

    assert await SyntheticRecords(session_factory).remove() == (1, 1, 0)
    assert set(await repository_rows(session_factory)) == {SYNTHETIC_C}


async def test_state_describes_the_synthetic_installation(
    session_factory: SessionFactory,
) -> None:
    records = SyntheticRecords(session_factory)
    assert await records.state() is None
    await _create_synthetic(session_factory, (SYNTHETIC_A, SYNTHETIC_B))

    state = await records.state()

    assert state is not None
    assert (state.suspended, state.uninstalled) == (False, False)
    assert state.active_repository_ids() == {SYNTHETIC_A, SYNTHETIC_B}
    assert state.removed_repository_ids() == set()
    assert state.any_switch_on() is False


def test_synthetic_ids_are_far_outside_githubs_range_and_fit_the_column() -> None:
    ids = (SYNTHETIC_INSTALLATION_ID, SYNTHETIC_ACCOUNT_ID, *SYNTHETIC_REPOSITORY_IDS)

    assert len(set(ids)) == len(ids)
    for value in ids:
        # GitHub's ids have about ten digits today; these have nineteen.
        assert 9 * 10**18 <= value <= 2**63 - 1
