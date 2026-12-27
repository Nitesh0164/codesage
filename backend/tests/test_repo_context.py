"""The four contexts of the data-access layer, and who can get one."""

import copy
import dataclasses
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from app.auth.permissions import Permission
from app.repositories import context
from app.repositories.context import (
    AdminContext,
    RepoGrant,
    StaleGrantError,
    SystemContext,
    UserContext,
    issue_admin_context,
    issue_repo_grant,
    require_admin,
    require_grant,
    require_user,
)
from support.accounts import SessionFactory

FRESH_AFTER = datetime(2026, 12, 23, 11, 0, tzinfo=UTC)
BAD_IDS = [0, -1, True, False, None, "7", 7.0, 2**63, [7]]


# --- UserContext --------------------------------------------------------------


def test_user_context_says_who() -> None:
    assert UserContext(7).user_id == 7
    assert UserContext(2**63 - 1).user_id == 2**63 - 1


@pytest.mark.parametrize("user_id", BAD_IDS)
def test_user_context_needs_a_real_id(user_id: object) -> None:
    with pytest.raises(ValueError, match="user id"):
        UserContext(user_id)  # type: ignore[arg-type]


def test_contexts_cannot_be_changed_after_they_were_made() -> None:
    user = UserContext(7)
    with pytest.raises(dataclasses.FrozenInstanceError):
        user.user_id = 8  # type: ignore[misc]
    admin = issue_admin_context(user_id=1, github_user_id=5, admin_github_ids={5})
    assert admin is not None
    with pytest.raises(dataclasses.FrozenInstanceError):
        admin.github_user_id = 6  # type: ignore[misc]


# --- AdminContext -------------------------------------------------------------


def test_admin_context_is_issued_for_a_listed_github_account() -> None:
    admin = issue_admin_context(user_id=3, github_user_id=5, admin_github_ids={5, 9})

    assert admin is not None
    assert (admin.user_id, admin.github_user_id) == (3, 5)


@pytest.mark.parametrize(
    ("user_id", "github_user_id", "admins"),
    [
        (3, 6, {5}),
        (3, 5, set()),
        (3, 5, frozenset()),
        # Our own id is listed, the GitHub id is not: not an admin.
        (5, 6, {5}),
        # True == 1 in Python. It is not the account with id 1.
        (3, True, {1}),
        (True, 5, {5}),
        (3, "5", {5}),
        (3, 5.0, {5}),
        (3, 0, {0}),
        (3, -5, {-5}),
        (0, 5, {5}),
        (3, None, {None}),
        (3, 2**63, {2**63}),
    ],
)
def test_admin_context_is_refused_for_everybody_else(
    user_id: object, github_user_id: object, admins: set[int]
) -> None:
    issued = issue_admin_context(
        user_id=user_id,  # type: ignore[arg-type]
        github_user_id=github_user_id,  # type: ignore[arg-type]
        admin_github_ids=admins,
    )

    assert issued is None


def test_admin_context_cannot_be_built_by_hand() -> None:
    with pytest.raises(TypeError):
        AdminContext(user_id=1, github_user_id=5)  # type: ignore[call-arg]
    for seal in (None, True, object(), "seal", 1):
        with pytest.raises(TypeError, match="admin check"):
            AdminContext(user_id=1, github_user_id=5, seal=seal)


def test_admin_context_cannot_be_copied_into_another_identity() -> None:
    admin = issue_admin_context(user_id=1, github_user_id=5, admin_github_ids={5})
    assert admin is not None

    with pytest.raises(ValueError, match="seal"):
        dataclasses.replace(admin, github_user_id=9)  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="seal"):
        dataclasses.replace(admin, user_id=9)  # type: ignore[call-arg]


def test_the_seal_is_not_part_of_what_a_context_shows_or_keeps() -> None:
    admin = issue_admin_context(user_id=1, github_user_id=5, admin_github_ids={5})
    assert admin is not None

    assert not hasattr(admin, "seal")
    assert "seal" not in repr(admin)
    assert "seal" not in dataclasses.asdict(admin)


# --- require_* ----------------------------------------------------------------

SYSTEM = SystemContext("context_tests")
ADMIN = issue_admin_context(user_id=1, github_user_id=5, admin_github_ids={5})
USER = UserContext(7)


@pytest.mark.parametrize(
    "ctx", [None, 7, "7", SYSTEM, ADMIN, object(), {"user_id": 7}, UserContext]
)
def test_require_user_accepts_a_user_context_only(ctx: object) -> None:
    with pytest.raises(TypeError, match="UserContext"):
        require_user(ctx)
    assert require_user(USER) is USER


@pytest.mark.parametrize("ctx", [None, 5, SYSTEM, USER, object(), AdminContext])
def test_require_admin_accepts_an_admin_context_only(ctx: object) -> None:
    with pytest.raises(TypeError, match="AdminContext"):
        require_admin(ctx)
    assert require_admin(ADMIN) is ADMIN


def test_a_system_context_is_never_a_user_or_an_admin() -> None:
    # The mistake these checks exist for: handing the all-seeing context
    # to a query that is meant to be limited to one user.
    with pytest.raises(TypeError):
        require_user(SYSTEM)
    with pytest.raises(TypeError):
        require_admin(SYSTEM)
    with pytest.raises(TypeError):
        require_grant(None, SYSTEM)  # type: ignore[arg-type]


def test_a_subclass_does_not_pass_as_the_real_thing() -> None:
    class LooksLikeAUser(UserContext):
        pass

    with pytest.raises(TypeError, match="UserContext"):
        require_user(LooksLikeAUser(7))


def test_something_that_only_looks_like_an_admin_is_refused() -> None:
    @dataclasses.dataclass(frozen=True)
    class Fake:
        user_id: int = 1
        github_user_id: int = 5

    with pytest.raises(TypeError, match="AdminContext"):
        require_admin(Fake())


# --- RepoGrant ----------------------------------------------------------------


def _issue(session: object, **changes: object) -> RepoGrant | None:
    values: dict[str, object] = {
        "user_id": 7,
        "repository_id": 3,
        "held": "write",
        "needed": Permission.READ,
        "fresh_after": FRESH_AFTER,
        **changes,
    }
    return issue_repo_grant(session, **values)  # type: ignore[arg-type]


async def test_grant_carries_user_repository_and_the_permission_held(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session, session.begin():
        grant = _issue(session)

        assert grant is not None
        assert (grant.user_id, grant.repository_id) == (7, 3)
        # What the user HOLDS, not what was asked for.
        assert grant.permission is Permission.WRITE
        assert grant.fresh_after == FRESH_AFTER
        assert grant.is_bound_to(session)
        assert require_grant(session, grant) is grant


@pytest.mark.parametrize(
    ("held", "needed", "issued"),
    [
        ("read", Permission.READ, True),
        ("read", Permission.TRIAGE, False),
        ("write", Permission.MAINTAIN, False),
        ("maintain", Permission.ADMIN, False),
        ("admin", Permission.ADMIN, True),
        ("owner", Permission.READ, False),
        ("", Permission.READ, False),
        (None, Permission.READ, False),
        (True, Permission.READ, False),
        ("ADMIN", Permission.READ, False),
    ],
)
async def test_no_grant_for_more_than_the_row_holds(
    session_factory: SessionFactory, held: object, needed: Permission, issued: bool
) -> None:
    async with session_factory() as session, session.begin():
        grant = _issue(session, held=held, needed=needed)

    assert (grant is not None) is issued


@pytest.mark.parametrize("needed", ["read", None, 0, True])
async def test_the_needed_permission_of_a_grant_must_be_a_real_one(
    session_factory: SessionFactory, needed: object
) -> None:
    async with session_factory() as session, session.begin():
        with pytest.raises(TypeError, match="Permission"):
            _issue(session, held="admin", needed=needed)


@pytest.mark.parametrize("bad", BAD_IDS)
async def test_no_grant_without_real_ids(
    session_factory: SessionFactory, bad: object
) -> None:
    async with session_factory() as session, session.begin():
        assert _issue(session, user_id=bad) is None
        assert _issue(session, repository_id=bad) is None


async def test_no_grant_without_an_open_transaction(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session:
        # Nothing was begun: a row lock could not be held.
        with pytest.raises(StaleGrantError, match="open transaction"):
            _issue(session)


async def test_grant_ends_with_its_transaction(session_factory: SessionFactory) -> None:
    async with session_factory() as session:
        async with session.begin():
            grant = _issue(session)
            assert grant is not None
            assert grant.is_bound_to(session)

        # Committed. What the grant said is no longer guaranteed.
        assert not grant.is_bound_to(session)
        with pytest.raises(StaleGrantError, match="another transaction"):
            require_grant(session, grant)

        # A NEW transaction on the very same session does not revive it.
        async with session.begin():
            await session.execute(text("SELECT 1"))
            assert not grant.is_bound_to(session)
            with pytest.raises(StaleGrantError):
                require_grant(session, grant)


async def test_grant_ends_when_its_transaction_is_rolled_back(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session:
        await session.begin()
        grant = _issue(session)
        assert grant is not None
        await session.rollback()

        assert not grant.is_bound_to(session)
        with pytest.raises(StaleGrantError):
            require_grant(session, grant)


async def test_grant_is_worth_nothing_in_another_session(
    session_factory: SessionFactory,
) -> None:
    async with (
        session_factory() as first,
        first.begin(),
        session_factory() as second,
        second.begin(),
    ):
        grant = _issue(first)
        assert grant is not None

        assert grant.is_bound_to(first)
        assert not grant.is_bound_to(second)
        with pytest.raises(StaleGrantError):
            require_grant(second, grant)


async def test_grant_cannot_be_built_or_altered_by_hand(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session, session.begin():
        grant = _issue(session)
        assert grant is not None

        with pytest.raises(TypeError):
            RepoGrant(  # type: ignore[call-arg]
                user_id=7,
                repository_id=3,
                permission=Permission.ADMIN,
                fresh_after=FRESH_AFTER,
                _transaction=session.sync_session.get_transaction(),
            )
        with pytest.raises(TypeError, match="access check"):
            RepoGrant(
                user_id=7,
                repository_id=3,
                permission=Permission.ADMIN,
                fresh_after=FRESH_AFTER,
                _transaction=session.sync_session.get_transaction(),
                seal=object(),
            )
        with pytest.raises(dataclasses.FrozenInstanceError):
            grant.permission = Permission.ADMIN  # type: ignore[misc]
        with pytest.raises(dataclasses.FrozenInstanceError):
            grant.repository_id = 4  # type: ignore[misc]
        with pytest.raises(dataclasses.FrozenInstanceError):
            grant.user_id = 8  # type: ignore[misc]
        # No "the same grant, but for repository 4" either.
        with pytest.raises(ValueError, match="seal"):
            dataclasses.replace(grant, repository_id=4)  # type: ignore[call-arg]
        with pytest.raises(ValueError, match="seal"):
            dataclasses.replace(grant, permission=Permission.ADMIN)  # type: ignore[call-arg]


async def test_a_copied_grant_says_the_same_and_ends_at_the_same_time(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session:
        async with session.begin():
            grant = _issue(session)
            assert grant is not None
            twin = copy.copy(grant)

            assert twin == grant
            assert twin.is_bound_to(session)

        assert not twin.is_bound_to(session)


async def test_require_grant_accepts_a_grant_only(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session, session.begin():
        for ctx in (None, 3, USER, SYSTEM, ADMIN, object()):
            with pytest.raises(TypeError, match="RepoGrant"):
                require_grant(session, ctx)


async def test_grant_does_not_show_its_transaction_when_printed(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session, session.begin():
        grant = _issue(session)

    assert "_transaction" not in repr(grant)
    assert "seal" not in repr(grant)


def test_the_seal_is_one_private_object() -> None:
    # Not a string, a number or a flag somebody could pass by accident.
    assert type(context._SEAL) is object
