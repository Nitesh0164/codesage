"""The rules for installation and repository events, against real PostgreSQL.

Every test talks to the throwaway test database through a session factory
whose work is rolled back afterwards. The events are synthetic.

Two clocks appear in these tests:

- ``t``: GitHub's own time of the event (``installation.updated_at``)
- ``received``: when the delivery first reached us

By default both are the same minute. Tests about ties set them apart.
"""

import asyncio
import io
from datetime import datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import configure_logging
from app.repositories import installations as store
from app.services import installations as installations_module
from app.services.installations import SyncResult
from support.installations import (
    INSTALLATION_ID,
    LOGIN_MARKER,
    OTHER_INSTALLATION_ID,
    REPO_A,
    REPO_B,
    REPO_C,
    REPO_NAME_MARKER,
    RecordingTokenCache,
    SessionFactory,
    TransactionalSync,
    at,
    envelope,
    installation_payload,
    installation_row,
    repositories_payload,
    repository_rows,
    snapshot,
    switch_on,
)

# "Now" for the service: long after every event time used below.
NOW = at(600)


@pytest.fixture
def tokens() -> RecordingTokenCache:
    return RecordingTokenCache()


@pytest.fixture
def service(
    session_factory: SessionFactory, tokens: RecordingTokenCache
) -> TransactionalSync:
    return TransactionalSync(session_factory, tokens, clock=lambda: NOW)


async def _installation(
    service: TransactionalSync,
    action: str,
    t: float,
    repositories: tuple[int, ...] = (),
    *,
    received: float | None = None,
    **installation: Any,
) -> SyncResult:
    arrived = at(t if received is None else received)
    installation_id = installation.get("installation_id", INSTALLATION_ID)
    return await service.on_installation(
        envelope("installation", action, arrived, installation_id=installation_id),
        installation_payload(action, at(t), repositories, **installation),
    )


async def _repositories(
    service: TransactionalSync,
    action: str,
    t: float,
    *repository_ids: int,
    received: float | None = None,
    **installation: Any,
) -> SyncResult:
    arrived = at(t if received is None else received)
    installation_id = installation.get("installation_id", INSTALLATION_ID)
    return await service.on_installation_repositories(
        envelope(
            "installation_repositories",
            action,
            arrived,
            installation_id=installation_id,
        ),
        repositories_payload(action, at(t), *repository_ids, **installation),
    )


async def _active(sessions: SessionFactory) -> set[int]:
    rows = await repository_rows(sessions)
    return {key for key, row in rows.items() if row.removed_at is None}


async def _removed(sessions: SessionFactory) -> set[int]:
    rows = await repository_rows(sessions)
    return {key for key, row in rows.items() if row.removed_at is not None}


# --- Install ------------------------------------------------------------------


async def test_install_stores_the_installation_and_its_repositories(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    result = await _installation(service, "created", 1, (REPO_A, REPO_B))

    assert result is SyncResult.APPLIED
    row = await installation_row(session_factory)
    assert row is not None
    assert row.is_active
    assert (row.account_login, row.account_type) == (LOGIN_MARKER, "User")
    assert row.repository_selection == "selected"
    assert row.github_updated_at == at(1)
    repositories = await repository_rows(session_factory)
    assert set(repositories) == {REPO_A, REPO_B}
    assert all(r.installation_id == row.id for r in repositories.values())
    assert all(r.private and r.removed_at is None for r in repositories.values())


async def test_new_repositories_start_with_reviews_and_sandbox_off(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1, (REPO_A,))
    await _repositories(service, "added", 2, REPO_B)

    repositories = await repository_rows(session_factory)

    assert len(repositories) == 2
    for row in repositories.values():
        assert row.reviews_enabled is False
        assert row.sandbox_approved is False


async def test_the_same_delivery_twice_changes_nothing_the_second_time(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    delivery = envelope("installation", "created", at(1))
    payload = installation_payload("created", at(1), (REPO_A, REPO_B))
    first = await service.on_installation(delivery, payload)
    before = await snapshot(session_factory)

    second = await service.on_installation(delivery, payload)

    assert (first, second) == (SyncResult.APPLIED, SyncResult.STALE)
    # Every column of every row, `updated_at` included.
    assert await snapshot(session_factory) == before


@pytest.mark.parametrize("action", ["added", "removed"])
async def test_a_repository_delivery_twice_changes_nothing_the_second_time(
    service: TransactionalSync, session_factory: SessionFactory, action: str
) -> None:
    await _installation(service, "created", 1, (REPO_A,))
    delivery = envelope("installation_repositories", action, at(2))
    payload = repositories_payload(
        action, at(2), REPO_A if action == "removed" else REPO_B
    )
    first = await service.on_installation_repositories(delivery, payload)
    before = await snapshot(session_factory)

    second = await service.on_installation_repositories(delivery, payload)

    assert (first, second) == (SyncResult.APPLIED, SyncResult.STALE)
    assert await snapshot(session_factory) == before


async def test_events_never_switch_reviews_or_sandbox_on_or_off_for_kept_repositories(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    # A person enabled REPO_A. Later events about the installation and about
    # other repositories must leave that decision alone, and must not copy
    # it to anything else. (An event that ADDS it again ends both: see
    # test_authorization_events.py.)
    await _installation(service, "created", 1, (REPO_A, REPO_B))
    await switch_on(session_factory, REPO_A)

    await _repositories(service, "added", 2, REPO_C)
    await _repositories(service, "removed", 3, REPO_B)
    await _installation(service, "new_permissions_accepted", 4)

    repositories = await repository_rows(session_factory)
    assert repositories[REPO_A].reviews_enabled is True
    assert repositories[REPO_A].sandbox_approved is True
    for other in (REPO_B, REPO_C):
        assert repositories[other].reviews_enabled is False
        assert repositories[other].sandbox_approved is False


async def test_account_data_follows_the_newest_event_only(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 5, login="first-name")

    await _repositories(service, "added", 6, REPO_A, login="renamed", selection="all")
    await _repositories(service, "added", 2, REPO_B, login="older-name")

    row = await installation_row(session_factory)
    assert row is not None
    assert (row.account_login, row.repository_selection) == ("renamed", "all")
    assert row.github_updated_at == at(6)


# --- Repositories added and removed ------------------------------------------


async def test_removed_repository_is_marked_and_both_switches_go_off(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1, (REPO_A, REPO_B))
    await switch_on(session_factory, REPO_A)

    result = await _repositories(service, "removed", 2, REPO_A)

    assert result is SyncResult.APPLIED
    repositories = await repository_rows(session_factory)
    removed = repositories[REPO_A]
    assert removed.removed_at == NOW
    assert removed.reviews_enabled is False
    assert removed.sandbox_approved is False
    # The row stays: later phases hang consent and history on it.
    assert repositories[REPO_B].removed_at is None


async def test_readded_repository_is_active_again_but_stays_switched_off(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1, (REPO_A,))
    await switch_on(session_factory, REPO_A)
    await _repositories(service, "removed", 2, REPO_A)

    result = await _repositories(service, "added", 3, REPO_A)

    assert result is SyncResult.APPLIED
    row = (await repository_rows(session_factory))[REPO_A]
    assert row.removed_at is None
    # Coming back is not consent: someone has to enable it again.
    assert (row.reviews_enabled, row.sandbox_approved) == (False, False)


async def test_stale_added_does_not_restore_a_removed_repository(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1, (REPO_A,))
    await _repositories(service, "removed", 5, REPO_A)
    before = await snapshot(session_factory)

    # An "added" that GitHub produced BEFORE the removal, processed after it
    # (a failed job that was redelivered, or a slow one).
    result = await _repositories(service, "added", 3, REPO_A)

    assert result is SyncResult.STALE
    assert await _removed(session_factory) == {REPO_A}
    assert await snapshot(session_factory) == before


async def test_stale_install_does_not_restore_a_removed_repository(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1, (REPO_A, REPO_B))
    await _repositories(service, "removed", 5, REPO_A)

    # The original "created" again. A redelivery keeps the arrival time of
    # the first attempt, so its clock is exactly the old one.
    result = await _installation(service, "created", 1, (REPO_A, REPO_B))

    assert result is SyncResult.STALE
    assert await _removed(session_factory) == {REPO_A}
    assert await _active(session_factory) == {REPO_B}


async def test_removal_that_arrives_first_still_blocks_the_older_added(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    # Out of order from the start: we never saw REPO_C being added.
    await _installation(service, "created", 1, (REPO_A,))

    removed = await _repositories(service, "removed", 5, REPO_C)
    added = await _repositories(service, "added", 3, REPO_C)

    assert (removed, added) == (SyncResult.APPLIED, SyncResult.STALE)
    # The removal left a marked row behind, and that row refuses the grant.
    assert await _removed(session_factory) == {REPO_C}


async def test_stale_removal_does_not_remove_a_readded_repository(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1, (REPO_A,))
    await _repositories(service, "removed", 3, REPO_A)
    await _repositories(service, "added", 5, REPO_A)

    result = await _repositories(service, "removed", 3, REPO_A, received=3.5)

    assert result is SyncResult.STALE
    assert await _active(session_factory) == {REPO_A}


async def test_arrival_time_decides_when_githubs_time_is_equal(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    # GitHub's timestamp has whole seconds; two events can share one.
    await _installation(service, "created", 1, (REPO_A,))
    await _repositories(service, "removed", 5, REPO_A, received=5.2)

    earlier = await _repositories(service, "added", 5, REPO_A, received=5.1)
    assert earlier is SyncResult.STALE
    assert await _removed(session_factory) == {REPO_A}

    later = await _repositories(service, "added", 5, REPO_A, received=5.3)
    assert later is SyncResult.APPLIED
    assert await _active(session_factory) == {REPO_A}


async def test_githubs_time_outranks_the_arrival_time(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1, (REPO_A,))
    await _repositories(service, "removed", 5, REPO_A, received=5)

    # Arrived much later, but GitHub says it happened before the removal.
    result = await _repositories(service, "added", 4, REPO_A, received=90)

    assert result is SyncResult.STALE
    assert await _removed(session_factory) == {REPO_A}


async def test_an_exact_tie_goes_to_the_removal(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1, (REPO_A,))
    await _repositories(service, "added", 5, REPO_B, received=5)

    removed = await _repositories(service, "removed", 5, REPO_B, received=5)
    added = await _repositories(service, "added", 5, REPO_B, received=5)

    assert (removed, added) == (SyncResult.APPLIED, SyncResult.STALE)
    assert await _removed(session_factory) == {REPO_B}


async def test_only_the_owning_installation_can_remove_a_repository(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1, (REPO_A,))
    await _installation(service, "created", 2, installation_id=OTHER_INSTALLATION_ID)

    result = await _repositories(
        service, "removed", 9, REPO_A, installation_id=OTHER_INSTALLATION_ID
    )

    assert result is SyncResult.STALE
    assert await _active(session_factory) == {REPO_A}


async def test_repository_that_moves_to_another_installation_starts_switched_off(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    # A transfer to another account: the new owner never gave consent.
    await _installation(service, "created", 1, (REPO_A,))
    await switch_on(session_factory, REPO_A)
    await _installation(service, "created", 2, installation_id=OTHER_INSTALLATION_ID)

    result = await _repositories(
        service, "added", 3, REPO_A, installation_id=OTHER_INSTALLATION_ID
    )

    assert result is SyncResult.APPLIED
    row = (await repository_rows(session_factory))[REPO_A]
    other = await installation_row(session_factory, OTHER_INSTALLATION_ID)
    assert other is not None
    assert row.installation_id == other.id
    assert (row.reviews_enabled, row.sandbox_approved) == (False, False)
    # The old installation's late "removed" no longer concerns this row.
    await _repositories(service, "removed", 4, REPO_A)
    assert await _active(session_factory) == {REPO_A}


async def test_more_repositories_than_one_statement_holds(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    many = tuple(range(10_000, 11_201))  # 1201: three statements

    result = await _installation(service, "created", 1, many)

    assert result is SyncResult.APPLIED
    assert await _active(session_factory) == set(many)


async def test_a_repository_listed_twice_is_stored_once(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1, (REPO_A, REPO_A, REPO_B))

    assert await _active(session_factory) == {REPO_A, REPO_B}


# --- Suspend and unsuspend ----------------------------------------------------


async def test_suspend_and_unsuspend(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1, (REPO_A,))

    suspended = await _installation(service, "suspend", 2, suspended_at=at(2))
    row = await installation_row(session_factory)
    assert row is not None
    assert suspended is SyncResult.APPLIED
    assert row.suspended_at == at(2)
    assert not row.is_active
    # The repositories are untouched; the installation as a whole is paused.
    assert await _active(session_factory) == {REPO_A}

    lifted = await _installation(service, "unsuspend", 3)
    row = await installation_row(session_factory)
    assert row is not None
    assert lifted is SyncResult.APPLIED
    assert row.suspended_at is None
    assert row.is_active


async def test_suspend_without_a_time_in_the_payload_uses_now(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1)

    await _installation(service, "suspend", 2)

    row = await installation_row(session_factory)
    assert row is not None
    assert row.suspended_at == NOW


async def test_stale_unsuspend_does_not_lift_a_suspension(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1)
    await _installation(service, "suspend", 5)
    before = await snapshot(session_factory)

    result = await _installation(service, "unsuspend", 3)

    assert result is SyncResult.STALE
    assert await snapshot(session_factory) == before


async def test_unsuspend_with_the_same_clock_as_the_suspension_does_not_lift_it(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1)
    await _installation(service, "suspend", 5, received=5)

    result = await _installation(service, "unsuspend", 5, received=5)

    assert result is SyncResult.STALE
    row = await installation_row(session_factory)
    assert row is not None
    assert row.suspended_at is not None


async def test_stale_suspend_does_not_suspend_again(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1)
    await _installation(service, "suspend", 3)
    await _installation(service, "unsuspend", 5)

    result = await _installation(service, "suspend", 3, received=3.5)

    assert result is SyncResult.STALE
    row = await installation_row(session_factory)
    assert row is not None
    assert row.is_active


async def test_unsuspend_that_arrives_first_blocks_the_older_suspend(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1)

    lifted = await _installation(service, "unsuspend", 5)
    suspended = await _installation(service, "suspend", 3)

    assert (lifted, suspended) == (SyncResult.APPLIED, SyncResult.STALE)
    row = await installation_row(session_factory)
    assert row is not None
    assert row.is_active


async def test_duplicate_suspend_changes_nothing(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1)
    delivery = envelope("installation", "suspend", at(2))
    payload = installation_payload("suspend", at(2), suspended_at=at(2))
    await service.on_installation(delivery, payload)
    before = await snapshot(session_factory)

    result = await service.on_installation(delivery, payload)

    assert result is SyncResult.STALE
    assert await snapshot(session_factory) == before


async def test_suspend_for_an_unknown_installation_is_remembered(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    # We missed "created". The row is created suspended, not active.
    result = await _installation(service, "suspend", 4)

    assert result is SyncResult.APPLIED
    row = await installation_row(session_factory)
    assert row is not None
    assert not row.is_active


# --- Uninstall is final -------------------------------------------------------


async def test_uninstall_marks_the_installation_and_all_its_repositories(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1, (REPO_A, REPO_B))
    await switch_on(session_factory, REPO_A)
    await _repositories(service, "removed", 2, REPO_B)
    first_removal = (await repository_rows(session_factory))[REPO_B].updated_at

    result = await _installation(service, "deleted", 3)

    assert result is SyncResult.APPLIED
    row = await installation_row(session_factory)
    assert row is not None
    assert row.uninstalled_at == NOW
    assert not row.is_active
    repositories = await repository_rows(session_factory)
    assert await _removed(session_factory) == {REPO_A, REPO_B}
    assert repositories[REPO_A].reviews_enabled is False
    assert repositories[REPO_A].sandbox_approved is False
    # A repository that was already removed is not touched a second time.
    assert repositories[REPO_B].updated_at == first_removal


@pytest.mark.parametrize(
    ("action", "t"),
    [("created", 9), ("unsuspend", 9), ("suspend", 9), ("new_permissions_accepted", 9)],
)
async def test_no_installation_event_revives_an_uninstalled_installation(
    service: TransactionalSync,
    session_factory: SessionFactory,
    action: str,
    t: float,
) -> None:
    await _installation(service, "created", 1, (REPO_A,))
    await _installation(service, "deleted", 3)
    before = await snapshot(session_factory)

    # Newer than the uninstall on every clock, and still refused.
    result = await _installation(service, action, t, (REPO_A, REPO_B))

    assert result is SyncResult.UNINSTALLED
    assert await snapshot(session_factory) == before


@pytest.mark.parametrize("action", ["added", "removed"])
async def test_no_repository_event_changes_an_uninstalled_installation(
    service: TransactionalSync, session_factory: SessionFactory, action: str
) -> None:
    await _installation(service, "created", 1, (REPO_A,))
    await _installation(service, "deleted", 3)
    before = await snapshot(session_factory)

    result = await _repositories(service, action, 9, REPO_A, REPO_B)

    assert result is SyncResult.UNINSTALLED
    assert await snapshot(session_factory) == before


async def test_duplicate_uninstall_changes_nothing(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1, (REPO_A,))
    await _installation(service, "deleted", 3)
    before = await snapshot(session_factory)

    result = await _installation(service, "deleted", 3)

    assert result is SyncResult.STALE
    assert await snapshot(session_factory) == before


async def test_uninstall_that_arrives_first_blocks_the_late_install(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    # We never saw "created". The uninstall leaves a marked row behind.
    deleted = await _installation(service, "deleted", 5)

    created = await _installation(service, "created", 1, (REPO_A,))

    assert (deleted, created) == (SyncResult.APPLIED, SyncResult.UNINSTALLED)
    row = await installation_row(session_factory)
    assert row is not None
    assert row.uninstalled_at is not None
    assert await repository_rows(session_factory) == {}


async def test_reinstall_under_a_new_id_takes_over_the_repositories(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    # GitHub gives a re-installation a new installation id.
    await _installation(service, "created", 1, (REPO_A,))
    await switch_on(session_factory, REPO_A)
    await _installation(service, "deleted", 3)

    result = await _installation(
        service, "created", 5, (REPO_A,), installation_id=OTHER_INSTALLATION_ID
    )

    assert result is SyncResult.APPLIED
    new = await installation_row(session_factory, OTHER_INSTALLATION_ID)
    old = await installation_row(session_factory)
    row = (await repository_rows(session_factory))[REPO_A]
    assert new is not None
    assert old is not None
    assert new.is_active
    assert not old.is_active
    assert row.installation_id == new.id
    assert row.removed_at is None
    assert (row.reviews_enabled, row.sandbox_approved) == (False, False)


async def test_late_uninstall_of_the_old_id_leaves_the_new_installation_alone(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    await _installation(service, "created", 1, (REPO_A,))
    # The re-installation is processed before the old uninstall.
    await _installation(
        service, "created", 5, (REPO_A,), installation_id=OTHER_INSTALLATION_ID
    )

    await _installation(service, "deleted", 3)

    assert await _active(session_factory) == {REPO_A}


# --- Cached tokens -------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "dropped"),
    [
        ("created", False),
        ("unsuspend", False),
        ("suspend", True),
        ("deleted", True),
        ("new_permissions_accepted", True),
    ],
)
async def test_which_installation_events_drop_the_cached_tokens(
    service: TransactionalSync,
    tokens: RecordingTokenCache,
    action: str,
    dropped: bool,
) -> None:
    await _installation(service, action, 1, (REPO_A,))

    assert tokens.dropped == ([INSTALLATION_ID] if dropped else [])


@pytest.mark.parametrize("action", ["added", "removed"])
async def test_repository_changes_drop_the_cached_tokens(
    service: TransactionalSync, tokens: RecordingTokenCache, action: str
) -> None:
    await _repositories(service, action, 1, REPO_A)

    assert tokens.dropped == [INSTALLATION_ID]


async def test_duplicates_and_stale_events_drop_the_cached_tokens_too(
    service: TransactionalSync, tokens: RecordingTokenCache
) -> None:
    # Dropping a cache entry is always safe, so it is not made to depend on
    # whether the database changed: a second run after a half-failed first
    # one must still clear the cache.
    await _installation(service, "created", 1, (REPO_A,))
    await _installation(service, "suspend", 5)
    await _installation(service, "suspend", 5)  # duplicate
    await _installation(service, "suspend", 2)  # stale
    await _installation(service, "deleted", 6)
    await _repositories(service, "removed", 7, REPO_A)  # uninstalled

    assert tokens.dropped == [INSTALLATION_ID] * 5


async def test_tokens_are_dropped_inside_the_transaction_before_the_commit(
    committing_sessions: SessionFactory,
) -> None:
    seen: list[datetime | None] = []

    class Inspecting(RecordingTokenCache):
        async def delete_installation(self, installation_id: int) -> int:
            # A different connection: it sees committed data only, and the
            # suspension is not committed yet.
            row = await installation_row(committing_sessions, installation_id)
            seen.append(row.suspended_at if row else None)
            return 0

    service = TransactionalSync(committing_sessions, Inspecting(), clock=lambda: NOW)
    await _installation(service, "created", 1)

    await _installation(service, "suspend", 2, suspended_at=at(2))

    assert seen == [None]
    row = await installation_row(committing_sessions)
    assert row is not None
    assert row.suspended_at == at(2)


async def test_failing_cache_rolls_the_whole_event_back(
    committing_sessions: SessionFactory,
) -> None:
    tokens = RecordingTokenCache()
    service = TransactionalSync(committing_sessions, tokens, clock=lambda: NOW)
    await _installation(service, "created", 1)
    tokens.fail = True

    # The exception leaves the transaction, so nothing of the event is
    # stored: the database never says "suspended" while the cache still
    # holds the old token.
    with pytest.raises(ConnectionError):
        await _installation(service, "suspend", 2)

    row = await installation_row(committing_sessions)
    assert row is not None
    assert row.suspended_at is None

    # The next attempt does both halves.
    tokens.fail = False
    assert await _installation(service, "suspend", 2) is SyncResult.APPLIED
    assert tokens.dropped == [INSTALLATION_ID]
    row = await installation_row(committing_sessions)
    assert row is not None
    assert row.suspended_at is not None


async def test_pending_changes_reach_the_database_before_the_cache_is_touched(
    committing_sessions: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tokens = RecordingTokenCache()
    service = TransactionalSync(committing_sessions, tokens, clock=lambda: NOW)
    await _installation(service, "created", 1)
    tokens.dropped.clear()

    # The suspension is a pending change of a loaded row. The database only
    # sees it when the session flushes, and here it refuses.
    async def refused(self: AsyncSession, objects: Any = None) -> None:
        raise RuntimeError("the database refused the change")

    monkeypatch.setattr(AsyncSession, "flush", refused)

    with pytest.raises(RuntimeError):
        await _installation(service, "suspend", 2)

    # Refused before the cache was asked to forget anything.
    assert tokens.dropped == []
    monkeypatch.undo()
    row = await installation_row(committing_sessions)
    assert row is not None
    assert row.suspended_at is None


async def test_database_error_surfaces_before_the_cache_is_touched(
    committing_sessions: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tokens = RecordingTokenCache()
    service = TransactionalSync(committing_sessions, tokens, clock=lambda: NOW)
    await _installation(service, "created", 1, (REPO_A,))

    async def broken(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("the database went away")

    monkeypatch.setattr(installations_module, "apply_repository_access", broken)

    with pytest.raises(RuntimeError):
        await _repositories(service, "removed", 2, REPO_A)

    # Nothing changed in the database, so nothing had to be invalidated.
    assert tokens.dropped == []


# --- One transaction per event -------------------------------------------------


async def test_a_failure_half_way_stores_nothing_of_the_event(
    committing_sessions: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = TransactionalSync(
        committing_sessions, RecordingTokenCache(), clock=lambda: NOW
    )

    async def broken(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("the database went away")

    # The installation row has been inserted when the repositories fail.
    with monkeypatch.context() as patch:
        patch.setattr(installations_module, "apply_repository_access", broken)
        with pytest.raises(RuntimeError):
            await _installation(service, "created", 1, (REPO_A,))

    assert await installation_row(committing_sessions) is None
    assert await repository_rows(committing_sessions) == {}


async def test_a_failed_uninstall_leaves_the_installation_installed(
    committing_sessions: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tokens = RecordingTokenCache()
    service = TransactionalSync(committing_sessions, tokens, clock=lambda: NOW)
    await _installation(service, "created", 1, (REPO_A,))

    async def broken(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("the database went away")

    with monkeypatch.context() as patch:
        patch.setattr(installations_module, "remove_all_repositories", broken)
        with pytest.raises(RuntimeError):
            await _installation(service, "deleted", 2)

    row = await installation_row(committing_sessions)
    assert row is not None
    assert row.uninstalled_at is None
    assert await _active(committing_sessions) == {REPO_A}
    # No commit, so the cache was not touched either.
    assert tokens.dropped == []


async def test_a_partly_failing_repository_event_stores_neither_list(
    committing_sessions: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = TransactionalSync(
        committing_sessions, RecordingTokenCache(), clock=lambda: NOW
    )
    await _installation(service, "created", 1, (REPO_A,))
    real = store.apply_repository_access

    async def fails_on_removal(*args: Any, **kwargs: Any) -> int:
        if not kwargs["granted"]:
            raise RuntimeError("the database went away")
        return await real(*args, **kwargs)

    payload = repositories_payload("added", at(2), REPO_B)
    payload["repositories_removed"] = payload["repositories_added"]
    with monkeypatch.context() as patch:
        patch.setattr(installations_module, "apply_repository_access", fails_on_removal)
        with pytest.raises(RuntimeError):
            await service.on_installation_repositories(
                envelope("installation_repositories", "added", at(2)), payload
            )

    # REPO_B was inserted before the failure and rolled back with it.
    assert set(await repository_rows(committing_sessions)) == {REPO_A}


async def test_two_events_for_a_new_installation_at_the_same_time(
    committing_sessions: SessionFactory,
) -> None:
    # Each on its own connection. Both try to create the installation row;
    # one INSERT wins, the other waits for the lock and then continues.
    service = TransactionalSync(
        committing_sessions, RecordingTokenCache(), clock=lambda: NOW
    )

    results = await asyncio.gather(
        _installation(service, "created", 1, (REPO_A,)),
        _repositories(service, "added", 2, REPO_B),
        _repositories(service, "added", 3, REPO_C),
    )

    assert set(results) == {SyncResult.APPLIED}
    assert await installation_row(committing_sessions) is not None
    assert await _active(committing_sessions) == {REPO_A, REPO_B, REPO_C}


async def test_removal_and_older_grant_at_the_same_time_end_removed(
    committing_sessions: SessionFactory,
) -> None:
    service = TransactionalSync(
        committing_sessions, RecordingTokenCache(), clock=lambda: NOW
    )
    await _installation(service, "created", 1, (REPO_A,))

    # Whichever runs first, the clocks decide the outcome.
    await asyncio.gather(
        _repositories(service, "added", 3, REPO_A),
        _repositories(service, "removed", 5, REPO_A),
    )

    assert await _removed(committing_sessions) == {REPO_A}


# --- Unknown actions and unusable payloads ------------------------------------


@pytest.mark.parametrize("action", ["codesage_synthetic_check", "renamed", None])
async def test_unknown_actions_are_ignored_without_reading_the_payload(
    service: TransactionalSync, session_factory: SessionFactory, action: str
) -> None:
    garbage = {"installation": "not even an object"}

    results = [
        await service.on_installation(envelope("installation", action, at(1)), garbage),
        await service.on_installation_repositories(
            envelope("installation_repositories", action, at(1)), garbage
        ),
        await service.on_authorization(
            envelope("github_app_authorization", action, at(1)), garbage
        ),
    ]

    assert results == [SyncResult.IGNORED_ACTION] * 3
    assert await installation_row(session_factory) is None


def _broken(change: str) -> dict[str, Any]:
    payload = installation_payload("created", at(1), (REPO_A,))
    installation = payload["installation"]
    if change == "no_updated_at":
        del installation["updated_at"]
    elif change == "time_without_zone":
        installation["updated_at"] = "2026-12-01T12:00:00"
    elif change == "id_as_text":
        installation["id"] = "4242"
    elif change == "id_as_bool":
        installation["id"] = True
    elif change == "negative_id":
        installation["id"] = -1
    elif change == "id_too_large":
        installation["id"] = 2**63
    elif change == "unknown_selection":
        installation["repository_selection"] = "some"
    elif change == "no_account":
        del installation["account"]
    elif change == "login_too_long":
        installation["account"]["login"] = "x" * 256
    elif change == "private_as_text":
        payload["repositories"][0]["private"] = "false"
    elif change == "repository_without_name":
        del payload["repositories"][0]["full_name"]
    elif change == "repositories_not_a_list":
        payload["repositories"] = {"id": REPO_A}
    else:  # pragma: no cover
        raise AssertionError(change)
    return payload


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ("no_updated_at", "installation.updated_at"),
        ("time_without_zone", "installation.updated_at"),
        ("id_as_text", "installation.id"),
        ("id_as_bool", "installation.id"),
        ("negative_id", "installation.id"),
        ("id_too_large", "installation.id"),
        ("unknown_selection", "installation.repository_selection"),
        ("no_account", "installation.account"),
        ("login_too_long", "installation.account.login"),
        ("private_as_text", "repositories.0.private"),
        ("repository_without_name", "repositories.0.full_name"),
        ("repositories_not_a_list", "repositories"),
    ],
)
async def test_unusable_payload_stores_nothing_and_logs_the_field_name_only(
    service: TransactionalSync,
    session_factory: SessionFactory,
    tokens: RecordingTokenCache,
    change: str,
    field: str,
) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    result = await service.on_installation(
        envelope("installation", "created", at(1)), _broken(change)
    )

    assert result is SyncResult.INVALID_PAYLOAD
    assert await installation_row(session_factory) is None
    assert await repository_rows(session_factory) == {}
    assert tokens.dropped == []
    logged = buffer.getvalue()
    assert "webhook_payload_invalid" in logged
    assert field in logged
    # Names of fields, never their content.
    assert LOGIN_MARKER not in logged
    assert REPO_NAME_MARKER not in logged


async def test_unusable_repository_payload_stores_nothing(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    payload = repositories_payload("removed", at(1), REPO_A)
    payload["repositories_removed"][0]["id"] = "701"

    result = await service.on_installation_repositories(
        envelope("installation_repositories", "removed", at(1)), payload
    )

    assert result is SyncResult.INVALID_PAYLOAD
    assert await installation_row(session_factory) is None


async def test_githubs_older_number_timestamps_are_understood(
    service: TransactionalSync, session_factory: SessionFactory
) -> None:
    # Older payloads carry seconds since 1970 instead of text.
    payload = installation_payload("created", at(1), (REPO_A,))
    payload["installation"]["updated_at"] = int(at(1).timestamp())

    result = await service.on_installation(
        envelope("installation", "created", at(1)), payload
    )

    assert result is SyncResult.APPLIED
    row = await installation_row(session_factory)
    assert row is not None
    assert row.github_updated_at == at(1)


# --- User authorization revoked -----------------------------------------------


async def test_revoked_authorization_of_an_unknown_account_changes_nothing(
    service: TransactionalSync,
    session_factory: SessionFactory,
    tokens: RecordingTokenCache,
) -> None:
    # What a revocation does to a user who signed in is tested in
    # test_access_revocation.py. This account never signed in.
    await _installation(service, "created", 0, (REPO_A,))
    tokens.dropped.clear()
    before = await snapshot(session_factory)
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    result = await service.on_authorization(
        envelope("github_app_authorization", "revoked", at(1)),
        {"action": "revoked", "sender": {"id": 31337, "login": LOGIN_MARKER}},
    )

    assert result is SyncResult.RECORDED
    assert await snapshot(session_factory) == before
    logged = buffer.getvalue()
    assert "github_authorization_revoked" in logged
    assert '"sender_id": 31337' in logged
    assert LOGIN_MARKER not in logged
    assert tokens.dropped == []


async def test_revoked_authorization_without_a_sender_is_invalid(
    service: TransactionalSync,
) -> None:
    result = await service.on_authorization(
        envelope("github_app_authorization", "revoked", at(1)), {"action": "revoked"}
    )

    assert result is SyncResult.INVALID_PAYLOAD


# --- Logs ------------------------------------------------------------------------


async def test_logs_hold_ids_and_counts_but_no_names(
    service: TransactionalSync,
) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    await _installation(service, "created", 1, (REPO_A, REPO_B))
    await _repositories(service, "removed", 2, REPO_A)
    await _installation(service, "suspend", 3)
    await _installation(service, "deleted", 4)

    logged = buffer.getvalue()
    assert logged.count('"event": "installation_sync"') == 4
    assert f'"installation_id": {INSTALLATION_ID}' in logged
    assert '"repositories_changed": 2' in logged
    assert '"cache_entries_dropped": 1' in logged
    assert LOGIN_MARKER not in logged
    assert REPO_NAME_MARKER not in logged
