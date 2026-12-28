"""``require_repo_access`` and the tenant-scoped queries, on PostgreSQL.

The rules first (one connection, everything rolled back), then the races:
what happens when access is taken away WHILE a request is being answered.
Those use sessions that really commit, each on its own connection.
"""

import asyncio
import io
import json
from collections.abc import Awaitable
from typing import Any

import pytest
from sqlalchemy import text

from app.auth.permissions import Permission
from app.core.errors import NotFoundError
from app.core.logging import configure_logging
from app.repositories import tenant, users
from app.repositories.context import (
    RepoGrant,
    StaleGrantError,
    SystemContext,
    UserContext,
)
from app.repositories.tenant import Denial
from app.services.revocation import end_github_access
from support.access import MAX_AGE
from support.accounts import SessionFactory
from support.authz import NO_SUCH_ID, TwoTenants, two_tenants
from support.installations import (
    INSTALLATION_ID,
    OTHER_INSTALLATION_ID,
    REPO_A,
    REPO_B,
    REPO_C,
    REPO_NAME_MARKER,
    at,
    envelope,
    installation_payload,
    repositories_payload,
)

ORDER = ["read", "triage", "write", "maintain", "admin"]
TEST = SystemContext("authz_tests")


@pytest.fixture
async def t(session_factory: SessionFactory) -> TwoTenants:
    return await two_tenants(session_factory)


@pytest.fixture
async def live(committing_sessions: SessionFactory) -> TwoTenants:
    """The same world, in sessions that really commit."""
    return await two_tenants(committing_sessions)


async def _decide(
    t: TwoTenants, user_id: int, repository_id: int, needed: Permission
) -> RepoGrant | Denial:
    fresh_after = t.world.clock() - MAX_AGE
    async with t.world.factory() as session, session.begin():
        return await tenant.authorize_repository(
            session,
            UserContext(user_id),
            repository_id,
            needed=needed,
            fresh_after=fresh_after,
        )


# --- What a user may see ------------------------------------------------------


async def test_user_reads_their_own_repository(t: TwoTenants) -> None:
    found = await t.world.repositories().get_for(t.alice, t.repo_a)

    assert found.repository_id == t.repo_a
    assert found.github_repository_id == REPO_A
    assert found.full_name == f"{REPO_NAME_MARKER}/{REPO_A}"
    assert found.private is True
    assert found.permission is Permission.ADMIN
    # Reviews are off until the owner consents (Phase 3).
    assert found.reviews_enabled is False


async def test_the_permission_is_the_users_own_per_repository(t: TwoTenants) -> None:
    service = t.world.repositories()

    assert (await service.get_for(t.alice, t.repo_b)).permission is Permission.READ
    assert (await service.get_for(t.bob, t.repo_c)).permission is Permission.WRITE


async def test_list_shows_exactly_the_users_own_repositories(t: TwoTenants) -> None:
    service = t.world.repositories()

    alice = await service.list_for(t.alice, limit=50)
    bob = await service.list_for(t.bob, limit=50)

    assert [(r.repository_id, r.permission.value) for r in alice.repositories] == [
        (t.repo_a, "admin"),
        (t.repo_b, "read"),
    ]
    assert [(r.repository_id, r.permission.value) for r in bob.repositories] == [
        (t.repo_c, "write")
    ]
    assert alice.access_is_fresh and bob.access_is_fresh
    assert alice.next_after is None


# --- Cross-tenant -------------------------------------------------------------


async def test_another_users_repository_does_not_exist_for_me(t: TwoTenants) -> None:
    service = t.world.repositories()

    for user, repository_id in (
        (t.bob, t.repo_a),
        (t.bob, t.repo_b),
        (t.alice, t.repo_c),
    ):
        with pytest.raises(NotFoundError):
            await service.get_for(user, repository_id)


async def test_every_refusal_is_the_same_error(t: TwoTenants) -> None:
    service = t.world.repositories()
    await t.world.execute(
        "UPDATE repo_access SET permission = 'read' WHERE repository_id = :id",
        id=t.repo_a,
    )

    async def refusal(action: Awaitable[Any]) -> tuple[type, str, int, str]:
        with pytest.raises(NotFoundError) as caught:
            await action
        error = caught.value
        return type(error), error.message, error.status_code, error.code

    authorizer = t.world.authorizer()

    async def too_low() -> None:
        async with t.world.factory() as session, session.begin():
            await authorizer.require_repo_access(
                session, t.alice, t.repo_a, Permission.ADMIN
            )

    seen = {
        await refusal(service.get_for(t.alice, NO_SUCH_ID)),
        await refusal(service.get_for(t.alice, t.repo_c)),
        await refusal(too_low()),
    }

    # "No such repository", "not yours" and "not enough rights" cannot be
    # told apart by the caller.
    assert seen == {(NotFoundError, "Resource not found.", 404, "not_found")}


async def test_a_user_without_any_sync_sees_nothing(t: TwoTenants) -> None:
    carol = await t.world.user(555, "carol-login-marker")
    service = t.world.repositories()

    page = await service.list_for(carol, limit=50)

    assert page.repositories == []
    assert page.access_synced_at is None
    assert page.access_is_fresh is False
    for repository_id in (t.repo_a, t.repo_b, t.repo_c):
        with pytest.raises(NotFoundError):
            await service.get_for(carol, repository_id)


async def test_the_same_repository_can_be_shared_with_different_rights(
    t: TwoTenants,
) -> None:
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.bob, i4242={REPO_A: "triage"}, i5151={REPO_C: "write"})
    service = t.world.repositories()

    assert (await service.get_for(t.alice, t.repo_a)).permission is Permission.ADMIN
    assert (await service.get_for(t.bob, t.repo_a)).permission is Permission.TRIAGE
    # Sharing one repository shares nothing else.
    with pytest.raises(NotFoundError):
        await service.get_for(t.bob, t.repo_b)


# --- Fail closed: access that no longer counts ---------------------------------


async def test_access_older_than_the_maximum_age_counts_for_nothing(
    t: TwoTenants,
) -> None:
    service = t.world.repositories()
    t.world.clock.advance(minutes=44, seconds=59)
    assert (await service.get_for(t.alice, t.repo_a)).repository_id == t.repo_a

    # Exactly the maximum age: no longer "younger than".
    t.world.clock.advance(seconds=1)

    with pytest.raises(NotFoundError):
        await service.get_for(t.alice, t.repo_a)
    page = await service.list_for(t.alice, limit=50)
    assert page.repositories == []
    # The frontend can tell "nothing to show" from "not confirmed lately".
    assert page.access_is_fresh is False
    assert page.access_synced_at is not None
    assert await _decide(t, t.alice.user_id, t.repo_a, Permission.READ) is (
        Denial.NOT_EFFECTIVE
    )


async def test_a_new_sync_makes_access_count_again(t: TwoTenants) -> None:
    service = t.world.repositories()
    t.world.clock.advance(hours=2)
    with pytest.raises(NotFoundError):
        await service.get_for(t.alice, t.repo_a)

    await t.world.sync(t.alice, i4242={REPO_A: "admin"})

    assert (await service.get_for(t.alice, t.repo_a)).permission is Permission.ADMIN
    # The sync no longer listed 702: gone.
    with pytest.raises(NotFoundError):
        await service.get_for(t.alice, t.repo_b)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE repositories SET removed_at = now() WHERE id = :repo",
        "UPDATE installations SET suspended_at = now() WHERE id = "
        "(SELECT installation_id FROM repositories WHERE id = :repo)",
        "UPDATE installations SET uninstalled_at = now() WHERE id = "
        "(SELECT installation_id FROM repositories WHERE id = :repo)",
        # A leftover of an earlier sync: not written by the latest one.
        "UPDATE repo_access SET synced_at = synced_at - interval '1 second' "
        "WHERE repository_id = :repo",
        # Moved to another installation (5151) since the row was written.
        "UPDATE repositories SET installation_id = (SELECT id FROM installations "
        "WHERE github_installation_id = 5151) WHERE id = :repo",
    ],
    ids=["removed", "suspended", "uninstalled", "leftover-row", "moved"],
)
async def test_a_row_that_does_not_count_gives_no_access(
    t: TwoTenants, statement: str
) -> None:
    assert OTHER_INSTALLATION_ID == 5151
    # The row itself is left in place on purpose: each condition has to
    # hold by itself, even if the code that normally deletes rows did not.
    await t.world.execute(statement, repo=t.repo_a)
    service = t.world.repositories()

    with pytest.raises(NotFoundError):
        await service.get_for(t.alice, t.repo_a)
    listed = await service.list_for(t.alice, limit=50)
    assert t.repo_a not in [r.repository_id for r in listed.repositories]
    assert await _decide(t, t.alice.user_id, t.repo_a, Permission.READ) is (
        Denial.NOT_EFFECTIVE
    )


async def test_uninstalling_takes_access_away_at_once(t: TwoTenants) -> None:
    await t.world.events().on_installation(
        envelope("installation", "deleted", at(5)),
        installation_payload("deleted", at(5)),
    )
    service = t.world.repositories()

    for repository_id in (t.repo_a, t.repo_b):
        with pytest.raises(NotFoundError):
            await service.get_for(t.alice, repository_id)
    assert (await service.list_for(t.alice, limit=50)).repositories == []
    # The other installation is not touched.
    assert (await service.get_for(t.bob, t.repo_c)).repository_id == t.repo_c


async def test_removing_one_repository_takes_only_that_one_away(
    t: TwoTenants,
) -> None:
    await t.world.events().on_installation_repositories(
        envelope("installation_repositories", "removed", at(5)),
        repositories_payload("removed", at(5), REPO_A),
    )
    service = t.world.repositories()

    with pytest.raises(NotFoundError):
        await service.get_for(t.alice, t.repo_a)
    assert (await service.get_for(t.alice, t.repo_b)).repository_id == t.repo_b


async def test_revoking_the_authorization_takes_everything_away(
    t: TwoTenants,
) -> None:
    async with t.world.factory() as session, session.begin():
        await end_github_access(session, TEST, t.alice.user_id, t.world.clock())
    service = t.world.repositories()

    for repository_id in (t.repo_a, t.repo_b):
        with pytest.raises(NotFoundError):
            await service.get_for(t.alice, repository_id)
    page = await service.list_for(t.alice, limit=50)
    assert page.repositories == []
    assert page.access_synced_at is None
    assert (await service.get_for(t.bob, t.repo_c)).repository_id == t.repo_c


# --- Permission levels: no escalation -------------------------------------------


@pytest.mark.parametrize("held", ORDER)
@pytest.mark.parametrize("needed", ORDER)
async def test_grant_only_if_the_users_role_is_high_enough(
    t: TwoTenants, held: str, needed: str
) -> None:
    await t.world.execute(
        "UPDATE repo_access SET permission = :held "
        "WHERE user_id = :user AND repository_id = :repo",
        held=held,
        user=t.alice.user_id,
        repo=t.repo_a,
    )
    authorizer = t.world.authorizer()

    async with t.world.factory() as session, session.begin():
        if ORDER.index(held) >= ORDER.index(needed):
            grant = await authorizer.require_repo_access(
                session, t.alice, t.repo_a, Permission(needed)
            )
            assert grant.permission is Permission(held)
            assert (grant.user_id, grant.repository_id) == (
                t.alice.user_id,
                t.repo_a,
            )
        else:
            with pytest.raises(NotFoundError):
                await authorizer.require_repo_access(
                    session, t.alice, t.repo_a, Permission(needed)
                )


async def test_my_rights_on_one_repository_say_nothing_about_another(
    t: TwoTenants,
) -> None:
    # Alice is admin of 701 and has read on 702.
    authorizer = t.world.authorizer()

    async with t.world.factory() as session, session.begin():
        await authorizer.require_repo_access(
            session, t.alice, t.repo_a, Permission.ADMIN
        )
        for needed in (Permission.TRIAGE, Permission.WRITE, Permission.ADMIN):
            with pytest.raises(NotFoundError):
                await authorizer.require_repo_access(session, t.alice, t.repo_b, needed)


async def test_another_users_rights_are_never_mine(t: TwoTenants) -> None:
    # Bob has write on 703. Alice has nothing there, whatever she asks for.
    authorizer = t.world.authorizer()

    async with t.world.factory() as session, session.begin():
        for needed in Permission:
            with pytest.raises(NotFoundError):
                await authorizer.require_repo_access(session, t.alice, t.repo_c, needed)
        with pytest.raises(NotFoundError):
            await authorizer.require_repo_access(
                session, t.bob, t.repo_c, Permission.MAINTAIN
            )


async def test_the_needed_permission_must_be_a_real_permission(
    t: TwoTenants,
) -> None:
    async with t.world.factory() as session, session.begin():
        with pytest.raises(TypeError, match="Permission"):
            await tenant.authorize_repository(
                session,
                UserContext(t.alice.user_id),
                t.repo_a,
                needed="read",  # type: ignore[arg-type]
                fresh_after=t.world.clock() - MAX_AGE,
            )


async def test_the_three_reasons_for_no(t: TwoTenants) -> None:
    alice = t.alice.user_id

    assert await _decide(t, alice, NO_SUCH_ID, Permission.READ) is Denial.NO_ACCESS_ROW
    assert await _decide(t, alice, t.repo_c, Permission.READ) is Denial.NO_ACCESS_ROW
    assert await _decide(t, alice, t.repo_b, Permission.WRITE) is (
        Denial.PERMISSION_TOO_LOW
    )
    granted = await _decide(t, alice, t.repo_b, Permission.READ)
    assert isinstance(granted, RepoGrant)


# --- The grant ----------------------------------------------------------------


async def test_a_grant_reads_its_own_repository_and_no_other(t: TwoTenants) -> None:
    authorizer = t.world.authorizer()

    async with t.world.factory() as session, session.begin():
        grant = await authorizer.require_repo_access(
            session, t.alice, t.repo_b, Permission.READ
        )
        found = await tenant.get_repository(session, grant)

    # There is no argument through which another repository could be named.
    assert found is not None
    assert found.repository_id == t.repo_b
    assert found.permission is Permission.READ


async def test_a_grant_is_good_for_its_whole_transaction(t: TwoTenants) -> None:
    authorizer = t.world.authorizer()

    async with t.world.factory() as session, session.begin():
        grant = await authorizer.require_repo_access(
            session, t.alice, t.repo_a, Permission.READ
        )
        first = await tenant.get_repository(session, grant)
        second = await tenant.get_repository(session, grant)

    assert first == second
    assert first is not None


async def test_a_kept_grant_is_refused_later(t: TwoTenants) -> None:
    authorizer = t.world.authorizer()
    async with t.world.factory() as session, session.begin():
        grant = await authorizer.require_repo_access(
            session, t.alice, t.repo_a, Permission.READ
        )

    # A later request, a later transaction: the old proof is worth nothing,
    # even though nothing about Alice's access has changed.
    async with t.world.factory() as session, session.begin():
        with pytest.raises(StaleGrantError):
            await tenant.get_repository(session, grant)


async def test_a_grant_is_refused_before_the_database_is_asked(
    t: TwoTenants,
) -> None:
    authorizer = t.world.authorizer()
    async with t.world.factory() as session, session.begin():
        grant = await authorizer.require_repo_access(
            session, t.alice, t.repo_a, Permission.READ
        )

    class NoDatabase:
        sync_session = None

    # `sync_session` is looked at, then the refusal comes; no query is sent.
    with pytest.raises((StaleGrantError, AttributeError)):
        await tenant.get_repository(NoDatabase(), grant)  # type: ignore[arg-type]


async def test_a_grant_whose_repository_moved_reads_nothing(t: TwoTenants) -> None:
    # The one change the row lock does not cover: the repository row itself
    # is given to another installation. The read repeats the conditions and
    # therefore still refuses.
    authorizer = t.world.authorizer()

    async with t.world.factory() as session, session.begin():
        grant = await authorizer.require_repo_access(
            session, t.alice, t.repo_a, Permission.READ
        )
        await session.execute(
            text(
                "UPDATE repositories SET installation_id = (SELECT id FROM "
                "installations WHERE github_installation_id = :other) WHERE id = :id"
            ),
            {"other": OTHER_INSTALLATION_ID, "id": t.repo_a},
        )

        assert await tenant.get_repository(session, grant) is None


async def test_the_fresh_limit_of_a_grant_is_the_one_it_was_checked_with(
    t: TwoTenants,
) -> None:
    authorizer = t.world.authorizer()

    async with t.world.factory() as session, session.begin():
        grant = await authorizer.require_repo_access(
            session, t.alice, t.repo_a, Permission.READ
        )
        assert grant.fresh_after == t.world.clock() - MAX_AGE
        # Time passes inside the request. The read uses the grant's own
        # limit: one request has one idea of "fresh".
        t.world.clock.advance(hours=5)

        assert await tenant.get_repository(session, grant) is not None


# --- Paging -------------------------------------------------------------------


async def _many(t: TwoTenants, count: int) -> list[int]:
    """Give Alice ``count`` repositories; returns our ids in order."""
    github_ids = list(range(801, 801 + count))
    await t.world.events().on_installation_repositories(
        envelope("installation_repositories", "added", at(3)),
        repositories_payload("added", at(3), *github_ids),
    )
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.alice, i4242={g: "read" for g in github_ids})
    return [await t.world.repo_id(g) for g in github_ids]


async def test_pages_follow_each_other_without_gaps_or_repeats(
    t: TwoTenants,
) -> None:
    ids = await _many(t, 7)
    service = t.world.repositories()

    seen: list[int] = []
    after: int | None = None
    sizes = []
    for _ in range(10):
        page = await service.list_for(t.alice, limit=3, after_id=after)
        seen += [r.repository_id for r in page.repositories]
        sizes.append(len(page.repositories))
        after = page.next_after
        if after is None:
            break

    assert seen == ids
    assert sizes == [3, 3, 1]


async def test_a_full_last_page_has_no_next_page(t: TwoTenants) -> None:
    ids = await _many(t, 6)
    service = t.world.repositories()

    first = await service.list_for(t.alice, limit=3)
    second = await service.list_for(t.alice, limit=3, after_id=first.next_after)

    assert first.next_after == ids[2]
    assert [r.repository_id for r in second.repositories] == ids[3:]
    assert second.next_after is None


async def test_the_largest_page_still_knows_whether_more_follow(
    t: TwoTenants,
) -> None:
    ids = await _many(t, 101)
    service = t.world.repositories()

    page = await service.list_for(t.alice, limit=100)

    assert len(page.repositories) == 100
    assert page.next_after == ids[99]
    rest = await service.list_for(t.alice, limit=100, after_id=page.next_after)
    assert [r.repository_id for r in rest.repositories] == ids[100:]
    assert rest.next_after is None


async def test_paging_never_reaches_into_another_users_rows(t: TwoTenants) -> None:
    service = t.world.repositories()

    # Bob starts "after" an id below Alice's repositories.
    page = await service.list_for(t.bob, limit=100, after_id=1)
    everything = await service.list_for(t.bob, limit=100)

    assert {r.repository_id for r in page.repositories} <= {t.repo_c}
    assert [r.repository_id for r in everything.repositories] == [t.repo_c]


@pytest.mark.parametrize("limit", [0, -1, 101, 1000, True, None, "10", 2.0])
async def test_a_page_size_out_of_range_is_refused(
    t: TwoTenants, limit: object
) -> None:
    with pytest.raises(ValueError, match="limit"):
        await t.world.repositories().list_for(t.alice, limit=limit)  # type: ignore[arg-type]


@pytest.mark.parametrize("limit", [0, -1, 102, True, None, "10"])
async def test_the_query_itself_refuses_a_page_size_out_of_range(
    t: TwoTenants, limit: object
) -> None:
    # A second line behind the service's own check.
    async with t.world.factory() as session, session.begin():
        with pytest.raises(ValueError, match="limit"):
            await tenant.list_repositories(
                session,
                UserContext(t.alice.user_id),
                fresh_after=t.world.clock() - MAX_AGE,
                limit=limit,  # type: ignore[arg-type]
            )


async def test_the_query_itself_never_returns_more_than_it_was_asked_for(
    t: TwoTenants,
) -> None:
    # The database stops at the limit. Cutting a long list down afterwards
    # would give the same page, after loading every row first.
    ids = await _many(t, 7)

    async with t.world.factory() as session, session.begin():
        found = await tenant.list_repositories(
            session,
            UserContext(t.alice.user_id),
            fresh_after=t.world.clock() - MAX_AGE,
            limit=3,
        )

    assert [r.repository_id for r in found] == ids[:3]


# --- A role CodeSage does not know ----------------------------------------------


async def test_a_role_codesage_does_not_know_grants_nothing(t: TwoTenants) -> None:
    # The column only accepts the five roles. Take that guarantee away (the
    # change is rolled back with the test) and store something else: the
    # code must not guess what "owner" may do.
    await t.world.execute(
        "ALTER TABLE repo_access DROP CONSTRAINT ck_repo_access_permission_known"
    )
    await t.world.execute(
        "UPDATE repo_access SET permission = 'owner' WHERE repository_id = :id",
        id=t.repo_a,
    )
    service = t.world.repositories()

    with pytest.raises(NotFoundError):
        await service.get_for(t.alice, t.repo_a)
    listed = await service.list_for(t.alice, limit=50)
    assert [r.repository_id for r in listed.repositories] == [t.repo_b]
    assert await _decide(t, t.alice.user_id, t.repo_a, Permission.READ) is (
        Denial.PERMISSION_TOO_LOW
    )


async def test_a_repository_that_moves_during_a_request_is_not_shown(
    t: TwoTenants, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Between the check and the read, the repository is given to another
    # installation. The read repeats the conditions; the service turns the
    # empty result into the usual 404.
    real = tenant.get_repository

    async def move_first(session: Any, grant: Any, **more: Any) -> Any:
        await session.execute(
            text(
                "UPDATE repositories SET installation_id = (SELECT id FROM "
                "installations WHERE github_installation_id = :other) WHERE id = :id"
            ),
            {"other": OTHER_INSTALLATION_ID, "id": grant.repository_id},
        )
        return await real(session, grant, **more)

    monkeypatch.setattr(tenant, "get_repository", move_first)

    with pytest.raises(NotFoundError):
        await t.world.repositories().get_for(t.alice, t.repo_a)


# --- Logs ---------------------------------------------------------------------


async def test_a_refusal_is_logged_with_ids_and_a_reason_only(t: TwoTenants) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    service = t.world.repositories()

    with pytest.raises(NotFoundError):
        await service.get_for(t.bob, t.repo_a)
    t.world.clock.advance(hours=3)
    with pytest.raises(NotFoundError):
        await service.get_for(t.alice, t.repo_a)

    lines = [json.loads(line) for line in buffer.getvalue().splitlines()]
    denied = [line for line in lines if line["event"] == "repo_access_denied"]
    assert [
        (d["user_id"], d["repository_id"], d["needed"], d["reason"]) for d in denied
    ] == [
        (t.bob.user_id, t.repo_a, "read", "no_access_row"),
        (t.alice.user_id, t.repo_a, "read", "not_effective"),
    ]
    assert set(denied[0]) == {
        "event",
        "user_id",
        "repository_id",
        "needed",
        "reason",
        "level",
        "logger",
        "timestamp",
    }
    assert REPO_NAME_MARKER not in buffer.getvalue()


async def test_reading_logs_no_repository_name(t: TwoTenants) -> None:
    buffer = io.StringIO()
    configure_logging("DEBUG", "json", stream=buffer)
    service = t.world.repositories()

    await service.get_for(t.alice, t.repo_a)
    await service.list_for(t.alice, limit=50)

    assert REPO_NAME_MARKER not in buffer.getvalue()
    assert "alice-login-marker" not in buffer.getvalue()


# --- Races: access taken away while a request is being answered ----------------


async def _is_waiting(task: "asyncio.Task[Any]", seconds: float = 0.6) -> bool:
    """True if the task has not finished after ``seconds``."""
    _, pending = await asyncio.wait({task}, timeout=seconds)
    return bool(pending)


async def _revoke(t: TwoTenants) -> None:
    async with t.world.factory() as session, session.begin():
        # As every real caller does (it is ``end_github_access``'s
        # condition): the user's row first, then the tokens. Without this
        # line the helper itself took the two locks in the opposite order
        # to a sync, and the two could deadlock, which is not what the
        # tests that use it are about.
        await users.lock_user(session, TEST, t.alice.user_id)
        await end_github_access(session, TEST, t.alice.user_id, t.world.clock())


async def _uninstall(t: TwoTenants) -> None:
    await t.world.events().on_installation(
        envelope("installation", "deleted", at(9), installation_id=INSTALLATION_ID),
        installation_payload("deleted", at(9), installation_id=INSTALLATION_ID),
    )


async def _suspend(t: TwoTenants) -> None:
    await t.world.events().on_installation(
        envelope("installation", "suspend", at(9)),
        installation_payload("suspend", at(9), suspended_at=at(9)),
    )


async def _remove_repository(t: TwoTenants) -> None:
    await t.world.events().on_installation_repositories(
        envelope("installation_repositories", "removed", at(9)),
        repositories_payload("removed", at(9), REPO_A),
    )


async def _lower_to_read(t: TwoTenants) -> None:
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.alice, i4242={REPO_A: "read", REPO_B: "read"})


async def _drop_from_sync(t: TwoTenants) -> None:
    t.world.clock.advance(minutes=1)
    await t.world.sync(t.alice, i4242={REPO_B: "read"})


@pytest.mark.parametrize(
    "take_away",
    [_revoke, _uninstall, _suspend, _remove_repository, _drop_from_sync],
    ids=["revocation", "uninstall", "suspend", "repository-removed", "sync-drops-it"],
)
async def test_access_cannot_be_taken_away_under_a_running_request(
    live: TwoTenants, take_away: Any
) -> None:
    authorizer = live.world.authorizer()
    service = live.world.repositories()

    async with live.world.factory() as session, session.begin():
        grant = await authorizer.require_repo_access(
            session, live.alice, live.repo_a, Permission.READ
        )
        change = asyncio.create_task(take_away(live))
        try:
            # The change needs the access row, which the request holds.
            assert await _is_waiting(change)
            # ... and so the request still reads what it was granted.
            found = await tenant.get_repository(session, grant)
            assert found is not None
            assert found.repository_id == live.repo_a
        except BaseException:
            change.cancel()
            raise

    # The request is over. Now the change goes through, completely.
    await asyncio.wait_for(change, timeout=10)
    with pytest.raises(NotFoundError):
        await service.get_for(live.alice, live.repo_a)


async def test_a_permission_cannot_be_lowered_under_a_running_request(
    live: TwoTenants,
) -> None:
    authorizer = live.world.authorizer()

    async with live.world.factory() as session, session.begin():
        grant = await authorizer.require_repo_access(
            session, live.alice, live.repo_a, Permission.ADMIN
        )
        change = asyncio.create_task(_lower_to_read(live))
        try:
            assert await _is_waiting(change)
            found = await tenant.get_repository(session, grant)
            assert found is not None
            assert found.permission is Permission.ADMIN
        except BaseException:
            change.cancel()
            raise

    await asyncio.wait_for(change, timeout=10)
    # From the next request on, the lower permission is what counts.
    async with live.world.factory() as session, session.begin():
        with pytest.raises(NotFoundError):
            await authorizer.require_repo_access(
                session, live.alice, live.repo_a, Permission.ADMIN
            )
        again = await authorizer.require_repo_access(
            session, live.alice, live.repo_a, Permission.READ
        )
        assert again.permission is Permission.READ


async def test_a_request_waits_for_a_revocation_that_is_under_way(
    live: TwoTenants,
) -> None:
    service = live.world.repositories()

    async with live.world.factory() as session, session.begin():
        # The revocation has deleted the rows but not committed yet.
        await end_github_access(session, TEST, live.alice.user_id, live.world.clock())
        request = asyncio.create_task(service.get_for(live.alice, live.repo_a))
        try:
            # It does not answer from the old state: it waits.
            assert await _is_waiting(request)
        except BaseException:
            request.cancel()
            raise

    # Committed: the request sees the row gone.
    with pytest.raises(NotFoundError):
        await asyncio.wait_for(request, timeout=10)


async def test_a_request_gets_through_if_the_revocation_is_rolled_back(
    live: TwoTenants,
) -> None:
    service = live.world.repositories()

    async with live.world.factory() as session:
        await session.begin()
        await end_github_access(session, TEST, live.alice.user_id, live.world.clock())
        request = asyncio.create_task(service.get_for(live.alice, live.repo_a))
        try:
            assert await _is_waiting(request)
        finally:
            await session.rollback()

    found = await asyncio.wait_for(request, timeout=10)
    assert found.repository_id == live.repo_a


async def test_a_request_waits_for_a_sync_and_then_sees_its_result(
    live: TwoTenants,
) -> None:
    # The case a single joined, locking query gets wrong: it would wait,
    # then compare the NEW row with the user's OLD sync time and refuse.
    service = live.world.repositories()
    new_time = live.world.clock() + MAX_AGE / 9

    async with live.world.factory() as session, session.begin():
        # What a sync does at the end, by hand: stamp the rows and the user
        # with the same new time, in one transaction.
        await session.execute(
            text("UPDATE repo_access SET synced_at = :at WHERE user_id = :user"),
            {"at": new_time, "user": live.alice.user_id},
        )
        await session.execute(
            text("UPDATE users SET access_synced_at = :at WHERE id = :user"),
            {"at": new_time, "user": live.alice.user_id},
        )
        request = asyncio.create_task(service.get_for(live.alice, live.repo_a))
        try:
            assert await _is_waiting(request)
        except BaseException:
            request.cancel()
            raise

    found = await asyncio.wait_for(request, timeout=10)
    assert found.repository_id == live.repo_a


async def test_readers_do_not_wait_for_each_other(live: TwoTenants) -> None:
    authorizer = live.world.authorizer()

    async with live.world.factory() as first, first.begin():
        await authorizer.require_repo_access(
            first, live.alice, live.repo_a, Permission.READ
        )
        # A second request for the same repository, while the first is open.
        other = asyncio.create_task(
            live.world.repositories().get_for(live.alice, live.repo_a)
        )
        found = await asyncio.wait_for(other, timeout=5)

    assert found.repository_id == live.repo_a


async def test_one_users_request_does_not_hold_up_another_users_revocation(
    live: TwoTenants,
) -> None:
    authorizer = live.world.authorizer()

    async with live.world.factory() as session, session.begin():
        await authorizer.require_repo_access(
            session, live.bob, live.repo_c, Permission.READ
        )
        # Alice's rows are not Bob's rows.
        await asyncio.wait_for(_revoke(live), timeout=5)

    with pytest.raises(NotFoundError):
        await live.world.repositories().get_for(live.alice, live.repo_a)


async def test_requests_syncs_and_revocations_together_never_deadlock(
    live: TwoTenants,
) -> None:
    service = live.world.repositories()

    async def read(user: Any, repository_id: int) -> str:
        try:
            await service.get_for(user, repository_id)
        except NotFoundError:
            return "refused"
        return "read"

    async def listing(user: Any) -> str:
        await service.list_for(user, limit=50)
        return "listed"

    readers = [
        read(user, repository_id)
        for _ in range(8)
        for user, repository_id in (
            (live.alice, live.repo_a),
            (live.alice, live.repo_b),
            (live.bob, live.repo_c),
            (live.bob, live.repo_a),
        )
    ]

    async def sync_that_may_lose() -> str:
        # A sync overtaken by the revocation is thrown away ("stale", or
        # "no_token" if the tokens were gone before it began). Both are
        # correct; what must not happen is an error.
        live.world.clock.advance(minutes=1)
        outcome = await live.world.try_sync(
            live.alice, i4242={REPO_A: "read", REPO_B: "read"}
        )
        return outcome.value

    changes: list[Awaitable[Any]] = [
        sync_that_may_lose(),
        _remove_repository(live),
        _revoke(live),
        listing(live.alice),
        listing(live.bob),
    ]

    results = await asyncio.wait_for(
        asyncio.gather(*readers, *changes, return_exceptions=True), timeout=30
    )

    # Nobody was chosen as a deadlock victim, nothing else went wrong.
    assert [r for r in results if isinstance(r, BaseException)] == []
    # Afterwards the state is simply "revoked".
    with pytest.raises(NotFoundError):
        await service.get_for(live.alice, live.repo_a)
    assert (await service.get_for(live.bob, live.repo_c)).repository_id == live.repo_c
