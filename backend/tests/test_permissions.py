"""The five repository roles and how they compare."""

import itertools

import pytest
from sqlalchemy import CheckConstraint

from app.auth.permissions import Permission, allows
from app.models import PERMISSION_LEVELS, Base, RepoAccess

ORDER = ["read", "triage", "write", "maintain", "admin"]


def test_the_roles_are_githubs_five_weakest_first() -> None:
    assert [member.value for member in Permission] == ORDER
    assert [member.rank for member in Permission] == [0, 1, 2, 3, 4]


def test_the_order_matches_what_the_database_column_accepts() -> None:
    # Two lists that must never drift apart: the one the comparison uses
    # and the one the CHECK constraint is written from.
    assert tuple(member.value for member in Permission) == PERMISSION_LEVELS
    table = Base.metadata.tables[RepoAccess.__tablename__]
    (check,) = [
        constraint
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
        and "permission_known" in str(constraint.name)
    ]
    for name in ORDER:
        assert f"'{name}'" in str(check.sqltext)


@pytest.mark.parametrize(("held", "needed"), list(itertools.product(ORDER, ORDER)))
def test_a_role_includes_every_weaker_one(held: str, needed: str) -> None:
    expected = ORDER.index(held) >= ORDER.index(needed)

    assert allows(held, Permission(needed)) is expected
    assert allows(Permission(held), Permission(needed)) is expected


@pytest.mark.parametrize(
    "held",
    [
        None,
        "",
        "owner",
        "Admin",
        "ADMIN",
        "admin ",
        " admin",
        "admin\n",
        "write,admin",
        "push",
        "pull",
        True,
        1,
        4,
        4.0,
        b"admin",
        ["admin"],
        {"admin": True},
        object(),
    ],
)
def test_anything_else_is_no_permission_at_all(held: object) -> None:
    # Not even the weakest role: an unknown value is never guessed at.
    for needed in Permission:
        assert allows(held, needed) is False
    assert Permission.parse(held) is None


def test_a_string_subclass_is_not_trusted_to_be_a_role() -> None:
    class Sneaky(str):
        def __eq__(self, other: object) -> bool:
            return True

        def __hash__(self) -> int:
            return hash("admin")

    assert Permission.parse(Sneaky("read")) is None
    assert allows(Sneaky("read"), Permission.ADMIN) is False


@pytest.mark.parametrize("needed", ["read", "admin", None, 0, True])
def test_the_needed_permission_must_be_a_real_one(needed: object) -> None:
    # What a route asks for is written in our code. A plain string there is
    # a mistake, and a mistake must not turn into "allowed".
    with pytest.raises(TypeError, match="Permission"):
        allows("admin", needed)  # type: ignore[arg-type]


def test_parse_returns_the_member_itself() -> None:
    for member in Permission:
        assert Permission.parse(member.value) is member
        assert Permission.parse(member) is member
