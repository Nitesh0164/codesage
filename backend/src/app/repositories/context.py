"""On whose behalf does a query run?

Every function of the data-access layer takes one of four objects as its
second argument and refuses to run without the right one (a fifth object,
``LiveAdminProof``, is evidence handed over IN ADDITION to a grant):

``SystemContext``
    The system itself is acting (a webhook job, the access sync, a command).
    Created as a module-level constant with a fixed reason. Never built
    from anything a request carries.

``UserContext``
    A signed-in user is asking. It only says WHO; it proves no access to
    anything. Queries that take it filter by this user's own, fresh access
    rows.

``RepoGrant``
    Proof that THIS user was checked for THIS repository with at least
    THIS permission, in THIS database transaction. Functions that read one
    repository on a user's behalf take a grant and nothing else: there is
    no way to hand them a bare repository id.

``AdminContext``
    Proof that the administrator check was made for this signed-in user.

``LiveAdminProof``
    GitHub itself said, a moment ago and asked with the user's own token,
    that this user administers this repository. A grant says what CodeSage
    has STORED about a user (up to ``ACCESS_MAX_AGE_MINUTES`` old); a proof
    says what GitHub answers NOW. Giving consent needs both.

``RepoGrant``, ``AdminContext`` and ``LiveAdminProof`` are sealed: their
constructors refuse to run unless they are called by the one function below
that makes the check part of creating the object. Python cannot make that
airtight (anything can be reached by somebody who tries), but it turns
"forgot the check" from an easy mistake into something a reviewer and a
guard test will see.
"""

from collections.abc import Collection
from dataclasses import InitVar, dataclass, field
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.permissions import Permission

_MAX_ID = 2**63 - 1

# Handed to the sealed constructors by the issuing functions below.
_SEAL = object()


def _is_id(value: object) -> bool:
    # `type(...) is int`: True is an int in Python and must not pass as 1.
    return type(value) is int and 0 < value <= _MAX_ID


class StaleGrantError(RuntimeError):
    """A grant was used outside the transaction it was issued in."""


@dataclass(frozen=True)
class SystemContext:
    """The system itself is acting. ``reason`` names the code path."""

    reason: str

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise ValueError("a SystemContext needs a reason")


@dataclass(frozen=True)
class UserContext:
    """A signed-in user is asking. Says who; grants nothing."""

    user_id: int

    def __post_init__(self) -> None:
        if not _is_id(self.user_id):
            raise ValueError("a UserContext needs a user id")


def _open_transaction(session: AsyncSession) -> object | None:
    """The session's current transaction, or ``None`` if none is open.

    SQLAlchemy creates a new transaction object for every transaction of a
    session, so "the same object" means "the same transaction".
    """
    transaction = session.sync_session.get_transaction()
    if transaction is None or not transaction.is_active:
        return None
    return transaction


@dataclass(frozen=True)
class RepoGrant:
    """This user may use this repository with this permission, now.

    "Now" is the transaction the grant was issued in. The check that
    produced it locked the user's access row until that transaction ends,
    so within it the grant stays true. After it, nothing is known any more:
    a grant kept and used later is refused (``StaleGrantError``).
    """

    user_id: int
    repository_id: int
    # What the user holds, as stored. At least what was asked for.
    permission: Permission
    # The freshness limit the check was made with. Scoped queries use the
    # same one, so "fresh" means one thing within a request.
    fresh_after: datetime
    _transaction: object = field(repr=False, compare=False)
    seal: InitVar[object]

    def __post_init__(self, seal: object) -> None:
        if seal is not _SEAL:
            raise TypeError("a RepoGrant is issued by the access check only")

    def is_bound_to(self, session: AsyncSession) -> bool:
        """True while the transaction this grant was issued in is open on
        this very session."""
        return _open_transaction(session) is self._transaction


def issue_repo_grant(
    session: AsyncSession,
    *,
    user_id: int,
    repository_id: int,
    held: object,
    needed: Permission,
    fresh_after: datetime,
) -> RepoGrant | None:
    """A grant, if ``held`` is at least ``needed``. Otherwise ``None``.

    Called by the one query that has just read and locked the user's access
    row (``app.repositories.tenant.authorize_repository``); ``held`` is
    that row's permission. The comparison happens HERE, so no caller can
    obtain a grant for a permission the row does not carry.
    """
    if type(needed) is not Permission:
        raise TypeError("the needed permission must be a Permission")
    role = Permission.parse(held)
    if role is None or role.rank < needed.rank:
        return None
    if not _is_id(user_id) or not _is_id(repository_id):
        return None
    transaction = _open_transaction(session)
    if transaction is None:
        # Without a transaction the row lock would be gone already.
        raise StaleGrantError("a grant needs an open transaction")
    return RepoGrant(
        user_id=user_id,
        repository_id=repository_id,
        permission=role,
        fresh_after=fresh_after,
        _transaction=transaction,
        seal=_SEAL,
    )


@dataclass(frozen=True)
class AdminContext:
    """This signed-in user passed the administrator check."""

    user_id: int
    github_user_id: int
    seal: InitVar[object]

    def __post_init__(self, seal: object) -> None:
        if seal is not _SEAL:
            raise TypeError("an AdminContext is issued by the admin check only")


def issue_admin_context(
    *, user_id: int, github_user_id: int, admin_github_ids: Collection[int]
) -> AdminContext | None:
    """An admin context, if this GitHub account is a configured admin.

    The membership test is part of creating the object: there is no other
    way to get one. ``admin_github_ids`` comes from the settings
    (``ADMIN_GITHUB_IDS``) and from nowhere else.
    """
    if not _is_id(user_id) or not _is_id(github_user_id):
        return None
    if github_user_id not in admin_github_ids:
        return None
    return AdminContext(user_id=user_id, github_user_id=github_user_id, seal=_SEAL)


@dataclass(frozen=True)
class LiveAdminProof:
    """GitHub answered: this user administers this repository.

    Not bound to a transaction (GitHub is never asked while one is open).
    It is bound to a MOMENT instead: ``asked_at`` is when the question was
    sent, on our own clock. Whoever takes a proof decides how old it may
    be and compares it with what the database says under a lock (see
    ``app.repositories.consents``).

    GitHub's ids, not ours: they are what GitHub was asked about. If the
    repository belongs to another installation by the time the proof is
    used, the ids no longer match and the proof is worth nothing.
    """

    user_id: int
    github_repository_id: int
    github_installation_id: int
    asked_at: datetime
    seal: InitVar[object]

    def __post_init__(self, seal: object) -> None:
        if seal is not _SEAL:
            raise TypeError("a LiveAdminProof is issued by the live check only")


def issue_live_admin_proof(
    *,
    user_id: int,
    github_repository_id: int,
    github_installation_id: int,
    answered: object,
    asked_at: datetime,
) -> LiveAdminProof | None:
    """A proof, if GitHub's answer is ``admin``. Otherwise ``None``.

    ``answered`` is the strongest role GitHub reported for the user on the
    repository, as text. The comparison happens HERE: no caller can obtain
    a proof for an answer that was anything else, or for no answer at all.
    """
    if Permission.parse(answered) is not Permission.ADMIN:
        return None
    if not all(
        _is_id(value)
        for value in (user_id, github_repository_id, github_installation_id)
    ):
        return None
    if type(asked_at) is not datetime or asked_at.tzinfo is None:
        raise ValueError("a proof needs the moment GitHub was asked")
    return LiveAdminProof(
        user_id=user_id,
        github_repository_id=github_repository_id,
        github_installation_id=github_installation_id,
        asked_at=asked_at,
        seal=_SEAL,
    )


# --- What a data-access function calls first --------------------------------
#
# `type(...) is`, not `isinstance`: a subclass could override anything, and
# none of these classes is meant to have one.


def require_user(ctx: object) -> UserContext:
    """Refuse anything that is not a ``UserContext``."""
    if type(ctx) is not UserContext:
        raise TypeError("a UserContext is required")
    return ctx


def require_grant(session: AsyncSession, ctx: object) -> RepoGrant:
    """Refuse anything but a grant issued in this session's transaction."""
    if type(ctx) is not RepoGrant:
        raise TypeError("a RepoGrant is required")
    if not ctx.is_bound_to(session):
        raise StaleGrantError("this grant belongs to another transaction")
    return ctx


def require_admin(ctx: object) -> AdminContext:
    """Refuse anything that is not an ``AdminContext``."""
    if type(ctx) is not AdminContext:
        raise TypeError("an AdminContext is required")
    return ctx


def require_live_admin_proof(proof: object) -> LiveAdminProof:
    """Refuse anything that is not a ``LiveAdminProof``."""
    if type(proof) is not LiveAdminProof:
        raise TypeError("a LiveAdminProof is required")
    return proof
