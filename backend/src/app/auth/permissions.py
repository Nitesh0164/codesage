"""GitHub's five repository roles, and how they compare.

A role includes every weaker one: somebody with ``write`` can do what
``read`` and ``triage`` can. "At least write" is therefore a comparison of
positions in one ordered list.

Anything that is not one of the five names is no permission at all. A value
CodeSage does not know (a role GitHub adds one day, a typo in the database)
allows nothing, instead of being guessed at.
"""

from enum import StrEnum


class Permission(StrEnum):
    # Weakest first. THE ORDER OF THESE LINES IS THE ORDER OF THE ROLES.
    # A test compares it with the list the database column is checked
    # against (``app.models.repo_access.PERMISSION_LEVELS``).
    READ = "read"
    TRIAGE = "triage"
    WRITE = "write"
    MAINTAIN = "maintain"
    ADMIN = "admin"

    @property
    def rank(self) -> int:
        """Position in the order, weakest = 0."""
        return _RANK[self]

    @classmethod
    def parse(cls, value: object) -> "Permission | None":
        """The role with exactly this name, or ``None``.

        Exactly: ``"Admin"``, ``"admin "`` and ``True`` are not roles.
        """
        if type(value) is str or type(value) is Permission:
            return _BY_NAME.get(str(value))
        return None


_RANK: dict[Permission, int] = {
    member: position for position, member in enumerate(Permission)
}
_BY_NAME: dict[str, Permission] = {member.value: member for member in Permission}


def allows(held: object, needed: Permission) -> bool:
    """Is the permission somebody holds at least the one that is needed?

    ``held`` is what the database says and may be anything; ``needed`` is
    chosen by our code and must be a real ``Permission``.
    """
    if type(needed) is not Permission:
        raise TypeError("the needed permission must be a Permission")
    role = Permission.parse(held)
    return role is not None and role.rank >= needed.rank
