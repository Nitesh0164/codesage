"""Queries for the ``repo_consents`` table.

``active_consents`` is THE definition of "this repository has consent".
Everything that asks the question is built on that one statement, so the
conditions exist exactly once (see ``app.models.repo_consent``).

Who may do what:

- **Give or withdraw consent**: a user, proven twice.

  1. A ``RepoGrant`` that carries the permission ``admin``: what CodeSage
     has stored about the user, checked in this transaction. The functions
     take the grant and nothing else that says who or which repository:
     nobody can record a consent for another person or for another
     repository than the one they were just checked for.
  2. A ``LiveAdminProof``: what GitHub answered a moment ago, asked with
     the user's own token. It must be this user's, at most
     ``PROOF_MAX_AGE`` old and about the repository and the installation
     the database shows under the lock.

  Giving ALWAYS needs both. Withdrawing has one way without the second
  (``withdraw_consent_unverified``, for the minutes in which GitHub cannot
  answer); that function writes its own ``audit_log`` row in the same
  transaction, so there is no unverified withdrawal without a record.
- **End consents that no longer hold** (repository removed or moved, App
  suspended or uninstalled): the system, at the end of every installation
  event.
- **Ask whether consent exists**: a user through a grant, the system by
  repository id.

Everything runs inside the caller's transaction: the functions never
commit.

Locks, when consent is given: the repository's row and the row of its
installation, ``FOR SHARE SKIP LOCKED``.

- ``FOR SHARE``: an installation event (removal, transfer, suspension,
  uninstall) changes exactly these rows. While a consent holds them, the event waits;
  when it goes on, the consent is committed and the event ends it
  (``end_invalid_consents``). No consent can slip in "behind" an event.
- ``SKIP LOCKED``: if an event already holds one of the rows, the consent
  does not wait for it; it is refused (``ConsentBusyError``, "try again").
  Waiting would be a deadlock: the event in turn waits for the access-row
  lock that the consenting user's grant holds.

One more lock, taken first by everything a PERSON does to a repository's
consent (give, withdraw): a transaction-level advisory lock on the
repository's id. It makes giving and withdrawing take turns. Without it a
withdrawal could slip between "nothing was revoked since GitHub was asked"
and the insert of ``record_consent``, and the consent would be back a
moment after somebody withdrew it. Installation events do not take this
lock (they are kept out by the row locks above), so it cannot be part of a
deadlock with them.

A proof never brings back what was ended after it
-------------------------------------------------
``record_consent`` refuses a proof if any consent of the repository was
ended at or after the moment GitHub was asked (``StaleProofError``):
withdrawn by somebody, or ended by an installation event. The request was
on its way before the consent ended; it must not undo that. Asking again
gets a new proof, from after the ending. (A consent that was replaced by a
newer one, reason ``superseded``, is not an ending in this sense.)
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import (
    BigInteger,
    Row,
    ScalarSelect,
    Select,
    any_,
    case,
    func,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.permissions import Permission, allows
from app.models import Installation, RepoAccess, RepoConsent, Repository, User
from app.repositories import audit_log
from app.repositories.consent_activations import HOLD_THE_TEXT, is_in_force
from app.repositories.context import (
    LiveAdminProof,
    RepoGrant,
    SystemContext,
    require_grant,
    require_live_admin_proof,
)
from app.repositories.repo_access import effective_rows

# How old GitHub's answer may be when it is used. One request asks GitHub
# and writes right afterwards; a minute is far more than that takes, and
# far less than anybody needs to lose a permission and have it noticed.
PROOF_MAX_AGE = timedelta(seconds=60)

# Why a withdrawal went through without GitHub's answer -> the fixed name
# it is recorded under in ``audit_log``.
UNVERIFIED_WITHDRAWALS = {
    "github_unavailable": "consent.withdraw_unverified.github_unavailable",
    "github_rate_limited": "consent.withdraw_unverified.github_rate_limited",
}


class AdminGrantRequiredError(RuntimeError):
    """Consent was given or withdrawn with a grant below ``admin``."""


class ConsentBusyError(RuntimeError):
    """An installation event is changing this repository right now.

    Nothing was written. The same request succeeds or is refused for good
    a moment later, when the event is through.
    """


class TextNotInForceError(RuntimeError):
    """The consent text of this process is not the one in force. Nothing was
    written: a process that is behind (or ahead) records no consent, and
    ends none that was given for the text that counts."""


class StaleProofError(RuntimeError):
    """GitHub's answer cannot be used for this write.

    It is too old, belongs to somebody else, is about another repository
    or installation than the database shows now, or a consent of the
    repository ended after GitHub was asked. Nothing was written. Asking
    GitHub again settles it.
    """


@dataclass(frozen=True)
class ConsentTarget:
    """What GitHub has to be asked about, and whether there is anything to
    withdraw."""

    github_repository_id: int
    github_installation_id: int
    has_open_consent: bool


@dataclass(frozen=True)
class ActiveConsent:
    consent_id: int
    repository_id: int
    consent_text_version: str
    granted_by_user_id: int
    granted_at: datetime


def _require(ctx: object) -> SystemContext:
    # `type(...) is`: no subclass may pass for the system.
    if type(ctx) is not SystemContext:
        raise TypeError("a SystemContext is required")
    return ctx


def _require_admin_grant(session: AsyncSession, ctx: object) -> RepoGrant:
    grant = require_grant(session, ctx)
    if not allows(grant.permission, Permission.ADMIN):
        raise AdminGrantRequiredError("consent needs the permission admin")
    return grant


def _require_proof(grant: RepoGrant, proof: object, now: datetime) -> LiveAdminProof:
    """The proof, if it is this user's and young enough."""
    checked = require_live_admin_proof(proof)
    if checked.user_id != grant.user_id:
        raise StaleProofError("the proof belongs to another user")
    age = now - checked.asked_at
    # Younger than nothing = from a clock that disagrees with ours.
    if age < timedelta(0) or age > PROOF_MAX_AGE:
        raise StaleProofError("the proof is too old")
    return checked


async def _take_turns(session: AsyncSession, repository_id: int) -> None:
    """Wait until nobody else is giving or withdrawing this repository's
    consent; hold the turn until the transaction ends."""
    await session.execute(
        select(
            func.pg_advisory_xact_lock(
                func.hashtextextended(f"codesage.repo_consent:{repository_id}", 0)
            )
        )
    )


async def _hold_repository(session: AsyncSession, repository_id: int) -> None:
    """Lock the repository's row until the transaction ends, or refuse.

    Ending a consent also changes the repository's row (a trigger switches
    its reviews off). An installation event locks repository rows FIRST and
    consent rows afterwards, so everybody else must do the same, or two
    transactions could each hold what the other one waits for. And nobody
    here may WAIT for the row either: the event may in turn be waiting for
    the access row this request holds. So: take it if it is free, refuse
    with "try again" if it is not.
    """
    locked = await session.execute(
        select(Repository.id)
        .where(Repository.id == repository_id)
        # FOR NO KEY UPDATE: what an UPDATE of ordinary columns takes.
        .with_for_update(key_share=True, skip_locked=True)
    )
    if locked.first() is None:
        raise ConsentBusyError("the repository is being changed right now")


def _place(grant: RepoGrant) -> Select[*tuple[Any, ...]]:
    """Where the grant's repository is right now, in GitHub's ids, with
    every condition that makes the user's access count."""
    return (
        effective_rows(grant.user_id, grant.fresh_after)
        .with_only_columns(
            RepoAccess.installation_id,
            RepoAccess.permission,
            User.github_user_id,
            Repository.github_repository_id,
            Installation.github_installation_id,
            Repository.agreements_void_until,
        )
        .where(RepoAccess.repository_id == grant.repository_id)
    )


def _require_same_place(proof: LiveAdminProof, place: Row[Any]) -> None:
    asked_about = (proof.github_repository_id, proof.github_installation_id)
    if asked_about != (place.github_repository_id, place.github_installation_id):
        raise StaleProofError("GitHub was asked about another place")


def _require_nothing_since(proof: LiveAdminProof, place: Row[Any]) -> None:
    """Since GitHub was asked, no event told us that the repository was away
    or the App suspended. There need not have been a consent to end.

    For giving consent and switching on only. Withdrawing never fails for
    this reason.
    """
    void_until = place.agreements_void_until
    if void_until is not None and proof.asked_at <= void_until:
        raise StaleProofError("the repository was away after GitHub was asked")


async def consent_target(session: AsyncSession, ctx: RepoGrant) -> ConsentTarget | None:
    """What a change of the grant's repository's consent is about.

    ``None``: the user's access no longer holds.
    """
    grant = _require_admin_grant(session, ctx)
    place = (await session.execute(_place(grant))).one_or_none()
    if place is None:
        return None
    unrevoked = await session.execute(
        select(RepoConsent.id).where(
            RepoConsent.repository_id == grant.repository_id,
            RepoConsent.revoked_at.is_(None),
        )
    )
    return ConsentTarget(
        github_repository_id=place.github_repository_id,
        github_installation_id=place.github_installation_id,
        has_open_consent=unrevoked.first() is not None,
    )


def active_consents(current_version: str) -> Select[*tuple[Any, ...]]:
    """The consents that count right now, for the text shown right now.

    THE definition of "has consent". A row counts only if every condition
    holds; anything else, including a consent for another text version, is
    no consent ("fail closed"). The caller adds further filters; it cannot
    remove a condition.
    """
    return (
        select(
            RepoConsent.id,
            RepoConsent.repository_id,
            RepoConsent.consent_text_version,
            RepoConsent.granted_by_user_id,
            RepoConsent.granted_at,
        )
        .join(Repository, Repository.id == RepoConsent.repository_id)
        .join(Installation, Installation.id == Repository.installation_id)
        .where(
            RepoConsent.revoked_at.is_(None),
            # Given for exactly the text that is shown today.
            RepoConsent.consent_text_version == current_version,
            # And that text is the one in force, not one this process still
            # (or already) believes in.
            is_in_force(current_version),
            # Still the installation that had the repository back then.
            RepoConsent.installation_id == Repository.installation_id,
            Repository.removed_at.is_(None),
            # And has been there without a break since the consent.
            or_(
                Repository.agreements_void_until.is_(None),
                RepoConsent.granted_at > Repository.agreements_void_until,
            ),
            Installation.uninstalled_at.is_(None),
            Installation.suspended_at.is_(None),
        )
    )


def repositories_with_consent(
    current_version: str,
    *,
    granted_before: datetime | None = None,
    consent_id: int | None = None,
) -> Select[*tuple[Any, ...]]:
    """The ids of the repositories that have a consent that counts, as a
    query of its own (for ``Repository.id.in_(...)`` in another query).

    ``granted_before`` asks for more: that this consent was given before
    that moment. A consent that ends closes its row and the next one is a
    new row, so a consent that counts now AND was given before a moment
    existed at that moment and at every one since. "Before" is strict: a
    consent from the very same moment is not enough.

    ``consent_id`` asks for this one consent and no other.
    """
    found = (
        active_consents(current_version)
        .with_only_columns(RepoConsent.repository_id)
        # Its tables are its own, not those of the query around it.
        .correlate(None)
    )
    if granted_before is not None:
        found = found.where(RepoConsent.granted_at < granted_before)
    if consent_id is not None:
        found = found.where(RepoConsent.id == consent_id)
    return found


def _as_consent(row: Row[Any] | None) -> ActiveConsent | None:
    if row is None:
        return None
    return ActiveConsent(
        consent_id=row.id,
        repository_id=row.repository_id,
        consent_text_version=row.consent_text_version,
        granted_by_user_id=row.granted_by_user_id,
        granted_at=row.granted_at,
    )


def consent_at_receipt(
    current_version: str, *, github_installation_id: int, github_repository_id: int
) -> ScalarSelect[int]:
    """The id of the consent that counts for a repository, named the way a
    webhook names it, as an expression for the statement that records the
    event. NULL if there is none."""
    return (
        active_consents(current_version)
        .with_only_columns(RepoConsent.id)
        .where(
            Repository.github_repository_id == github_repository_id,
            Installation.github_installation_id == github_installation_id,
        )
        .scalar_subquery()
    )


async def active_consent_for_grant(
    session: AsyncSession, ctx: RepoGrant, *, current_version: str
) -> ActiveConsent | None:
    """The consent of the grant's repository, if it has one that counts.

    Takes no repository id: the grant says which one. Any permission will
    do; who may see the repository may know whether reviews are allowed.
    """
    grant = require_grant(session, ctx)
    found = await session.execute(
        active_consents(current_version).where(
            RepoConsent.repository_id == grant.repository_id
        )
    )
    return _as_consent(found.one_or_none())


async def consent_ended_since(
    session: AsyncSession, ctx: RepoGrant, since: datetime
) -> bool:
    """Whether any consent of the grant's repository ended at or after
    ``since``, for whatever reason (a replaced one included)."""
    grant = require_grant(session, ctx)
    found = await session.execute(
        select(RepoConsent.id)
        .where(
            RepoConsent.repository_id == grant.repository_id,
            RepoConsent.revoked_at >= since,
        )
        .limit(1)
    )
    return found.first() is not None


async def active_consent_for_repository(
    session: AsyncSession,
    ctx: SystemContext,
    repository_id: int,
    *,
    current_version: str,
) -> ActiveConsent | None:
    """The same question, asked by the system (a job about to process a
    pull request)."""
    _require(ctx)
    found = await session.execute(
        active_consents(current_version).where(
            RepoConsent.repository_id == repository_id
        )
    )
    return _as_consent(found.one_or_none())


async def record_consent(
    session: AsyncSession,
    ctx: RepoGrant,
    *,
    version: str,
    proof: LiveAdminProof,
    now: datetime,
) -> ActiveConsent | None:
    """The grant's user accepts the consent text ``version`` for the
    grant's repository. Returns the consent that is active afterwards.

    ``None``: the user's access no longer holds (the repository moved to
    another installation since the grant was issued); nothing was written.

    ``ConsentBusyError``: an installation event is changing the repository
    at this moment; nothing was written.

    ``StaleProofError``: GitHub's answer cannot be used (see the class);
    nothing was written.

    ``TextNotInForceError``: ``version`` is not the text in force; nothing
    was written.

    All in the grant's transaction:

    1. Wait for the turn (advisory lock), then lock the repository's row
       and its installation's row (see the module text). From here until
       the commit nobody can withdraw, and no event can remove or move the
       repository or end the installation.
    2. Read the user's access row again, with every condition that makes
       it count. Who consents and under which installation comes from
       THAT row, not from an argument and not from the repository's row
       alone: a repository that changed owner a moment ago must not get a
       consent from its previous administrator under its new owner.
    3. Compare with the proof: the same repository, the same installation,
       no consent of the repository ended since GitHub was asked, and no
       event since then says that the repository was away.
    4. End an unrevoked consent that cannot count any more: for another
       text version, or under another installation.
    5. Insert, unless an unrevoked consent exists (then that one is the
       answer: consenting twice gives one row, also when two
       administrators do it at the same moment).
    """
    grant = _require_admin_grant(session, ctx)
    checked = _require_proof(grant, proof, now)
    # Before any row: an activation takes them in this order too.
    await session.execute(HOLD_THE_TEXT)
    await _take_turns(session, grant.repository_id)
    locked = await session.execute(
        select(Repository.id)
        .join(Installation, Installation.id == Repository.installation_id)
        .where(Repository.id == grant.repository_id)
        .with_for_update(read=True, skip_locked=True, of=[Repository, Installation])
    )
    if locked.first() is None:
        raise ConsentBusyError("the repository is being changed right now")
    # No activation can be under way: we hold the text.
    in_force = await session.execute(select(is_in_force(version)))
    if in_force.scalar_one() is not True:
        raise TextNotInForceError("this consent text is not in force")
    access = (await session.execute(_place(grant))).one_or_none()
    if access is None or not allows(access.permission, Permission.ADMIN):
        return None
    _require_same_place(checked, access)
    _require_nothing_since(checked, access)
    ended_since = await session.execute(
        select(RepoConsent.id)
        .where(
            RepoConsent.repository_id == grant.repository_id,
            RepoConsent.revoked_at >= checked.asked_at,
            RepoConsent.revoke_reason != "superseded",
        )
        .limit(1)
    )
    if ended_since.first() is not None:
        raise StaleProofError("a consent ended after GitHub was asked")

    await session.execute(
        update(RepoConsent)
        .where(
            RepoConsent.repository_id == grant.repository_id,
            RepoConsent.revoked_at.is_(None),
            or_(
                RepoConsent.consent_text_version != version,
                RepoConsent.installation_id != access.installation_id,
            ),
        )
        .values(
            revoked_at=func.greatest(now, RepoConsent.granted_at),
            revoke_reason=case(
                (
                    RepoConsent.installation_id != access.installation_id,
                    "repository_moved",
                ),
                else_="superseded",
            ),
        )
    )
    await session.execute(
        insert(RepoConsent)
        .values(
            repository_id=grant.repository_id,
            installation_id=access.installation_id,
            granted_by_user_id=grant.user_id,
            granted_by_github_user_id=access.github_user_id,
            consent_text_version=version,
            granted_at=now,
        )
        .on_conflict_do_nothing(
            index_elements=[RepoConsent.repository_id],
            index_where=RepoConsent.revoked_at.is_(None),
        )
    )
    return await active_consent_for_grant(session, grant, current_version=version)


async def _end_by_user(session: AsyncSession, grant: RepoGrant, now: datetime) -> bool:
    """End whatever is unrevoked for the grant's repository, in the grant's
    user's name. True if there was something to end."""
    result = await session.execute(
        update(RepoConsent)
        .where(
            RepoConsent.repository_id == grant.repository_id,
            RepoConsent.revoked_at.is_(None),
        )
        .values(
            revoked_at=func.greatest(now, RepoConsent.granted_at),
            revoked_by_user_id=grant.user_id,
            revoke_reason="user",
        )
        .returning(RepoConsent.id)
    )
    return result.first() is not None


async def withdraw_consent(
    session: AsyncSession, ctx: RepoGrant, *, proof: LiveAdminProof, now: datetime
) -> bool:
    """The grant's user withdraws the consent of the grant's repository,
    and GitHub has just confirmed that they administer it.

    Ends whatever is unrevoked, whichever text it was given for. True if
    there was something to end. It cannot be undone; a new consent is a
    new row.

    ``StaleProofError``: GitHub's answer cannot be used; nothing was
    written.
    """
    grant = _require_admin_grant(session, ctx)
    checked = _require_proof(grant, proof, now)
    await _take_turns(session, grant.repository_id)
    place = (await session.execute(_place(grant))).one_or_none()
    if place is None:
        return False
    _require_same_place(checked, place)
    await _hold_repository(session, grant.repository_id)
    return await _end_by_user(session, grant, now)


async def withdraw_consent_unverified(
    session: AsyncSession,
    ctx: RepoGrant,
    *,
    reason: str,
    method: str,
    route: str,
    request_id: str,
    now: datetime,
) -> bool:
    """The same withdrawal WITHOUT GitHub's answer, on the stored
    permission alone, and on record.

    Only for the time GitHub cannot answer at all (``reason`` is one of
    ``UNVERIFIED_WITHDRAWALS``). The caller must never use it after GitHub
    said no. Withdrawing only ever stops processing, so the worst a stale
    stored permission can do here is switch reviews off.

    If a consent was ended, one ``audit_log`` row is written in the same
    transaction: both are stored or neither is.
    """
    grant = _require_admin_grant(session, ctx)
    action = UNVERIFIED_WITHDRAWALS.get(reason)
    if action is None:
        raise ValueError("not a reason to withdraw without GitHub's answer")
    await _take_turns(session, grant.repository_id)
    await _hold_repository(session, grant.repository_id)
    ended = await _end_by_user(session, grant, now)
    if ended:
        await audit_log.add_repository_entry(
            session,
            grant,
            action=action,
            method=method,
            route=route,
            request_id=request_id,
            now=now,
        )
    return ended


async def _lock_repositories_with_open_consents(
    session: AsyncSession, installation_id: int
) -> None:
    """Before an event ends consents: lock the repository rows concerned,
    in the order of their ids, and WAIT for them.

    Repository row first, consent row second, for everybody (see
    ``_hold_repository``). The event may wait: whoever holds one of these
    rows holds it for one short statement and waits for nothing the event
    has.
    """
    concerned = (
        select(RepoConsent.repository_id)
        .join(Repository, Repository.id == RepoConsent.repository_id)
        .where(
            RepoConsent.revoked_at.is_(None),
            or_(
                RepoConsent.installation_id == installation_id,
                Repository.installation_id == installation_id,
            ),
        )
    )
    await session.execute(
        select(Repository.id)
        .where(Repository.id.in_(concerned))
        .order_by(Repository.id)
        .with_for_update(key_share=True)
    )


async def end_invalid_consents(
    session: AsyncSession, ctx: SystemContext, installation_id: int, *, now: datetime
) -> int:
    """End every consent an installation event made invalid. Returns how
    many.

    Looks at what is stored, not at what the event said, so it is right
    for duplicates and for events that arrive late or in the wrong order:
    of all unrevoked consents that belong to this installation (given
    under it, or for a repository that is its own now), it ends those

    - whose installation is uninstalled      -> ``installation_ended``
    - whose repository belongs to another
      installation than the consent names    -> ``repository_moved``
    - whose installation is suspended        -> ``installation_suspended``
    - whose repository is marked as removed  -> ``repository_removed``
    - that are not younger than the repository's
      ``agreements_void_until``              -> ``repository_removed``

    The last one needs no event that says "removed". A repository that is
    here already and is ADDED again was away in between, also if the news
    of its leaving is late, or never comes. Whatever was agreed before the
    "added" reached us was agreed about an earlier stay.

    Ended is final. A repository that comes back, and an installation
    whose suspension is lifted, need a new consent.
    """
    _require(ctx)
    suspended = (
        select(Installation.id)
        .where(
            Installation.id == RepoConsent.installation_id,
            Installation.suspended_at.is_not(None),
        )
        .exists()
    )
    uninstalled = (
        select(Installation.id)
        .where(
            Installation.id == RepoConsent.installation_id,
            Installation.uninstalled_at.is_not(None),
        )
        .exists()
    )
    moved = Repository.installation_id != RepoConsent.installation_id
    await _lock_repositories_with_open_consents(session, installation_id)
    result = await session.execute(
        update(RepoConsent)
        .where(
            RepoConsent.repository_id == Repository.id,
            RepoConsent.revoked_at.is_(None),
            or_(
                RepoConsent.installation_id == installation_id,
                Repository.installation_id == installation_id,
            ),
            or_(
                uninstalled,
                moved,
                suspended,
                Repository.removed_at.is_not(None),
                RepoConsent.granted_at <= Repository.agreements_void_until,
            ),
        )
        .values(
            revoked_at=func.greatest(now, RepoConsent.granted_at),
            revoke_reason=case(
                (uninstalled, "installation_ended"),
                (moved, "repository_moved"),
                (suspended, "installation_suspended"),
                else_="repository_removed",
            ),
        )
        .returning(RepoConsent.id)
    )
    return len(result.all())


async def end_consents_given_until(
    session: AsyncSession,
    ctx: SystemContext,
    installation_id: int,
    until: datetime,
    *,
    now: datetime,
) -> int:
    """End every open consent given under this installation at or before
    ``until``, as ended by a suspension. Returns how many.

    For the one case the stored state cannot show: a "suspend" event that
    arrives AFTER the "unsuspend" that followed it. The installation is
    not suspended any more, yet it was, and every consent from before the
    suspension was lifted has to go. Consents given after ``until`` (the
    moment the "unsuspend" was received) were given by an administrator
    of the unsuspended installation and stay.
    """
    _require(ctx)
    await _lock_repositories_with_open_consents(session, installation_id)
    result = await session.execute(
        update(RepoConsent)
        .where(
            RepoConsent.installation_id == installation_id,
            RepoConsent.revoked_at.is_(None),
            RepoConsent.granted_at <= until,
        )
        .values(
            revoked_at=func.greatest(now, RepoConsent.granted_at),
            revoke_reason="installation_suspended",
        )
        .returning(RepoConsent.id)
    )
    return len(result.all())


async def end_consents_for_older_texts(
    session: AsyncSession, ctx: SystemContext, version: str, *, now: datetime
) -> int:
    """``version`` was put into force: end every open consent for another
    text, in every repository. Returns how many."""
    _require(ctx)
    older = select(RepoConsent.repository_id).where(
        RepoConsent.revoked_at.is_(None),
        RepoConsent.consent_text_version != version,
    )
    # Repository rows first, in the order of their ids, as everybody.
    await session.execute(
        select(Repository.id)
        .where(Repository.id.in_(older))
        .order_by(Repository.id)
        .with_for_update(key_share=True)
    )
    result = await session.execute(
        update(RepoConsent)
        .where(
            RepoConsent.revoked_at.is_(None),
            RepoConsent.consent_text_version != version,
        )
        .values(
            revoked_at=func.greatest(now, RepoConsent.granted_at),
            revoke_reason="superseded",
        )
        .returning(RepoConsent.id)
    )
    return len(result.all())


async def end_consents_of_repositories_seen_elsewhere(
    session: AsyncSession,
    ctx: SystemContext,
    installation_id: int,
    github_repository_ids: Sequence[int],
    *,
    seen_at: datetime,
    now: datetime,
) -> int:
    """An event says these repositories are, or were, in this installation.
    End the open consents of those that belong to ANOTHER one now. Returns
    how many.

    Transfer away and back, with the news of the other owner arriving last:
    the event is stale and moves nothing, but it proves that the repository
    was gone. Consents given up to ``seen_at``, when the event was received,
    end; one that was given later was given knowing where the repository is,
    and stays.

    It can end one consent too many: if an event of an owner BEFORE the
    present one is delivered after the present one's administrator
    consented. They have to consent again. The other way round, code would
    be sent on a consent that had ended.
    """
    _require(ctx)
    # One array, one bound value: an event may name more repositories than
    # a statement may have values.
    named = Repository.github_repository_id == any_(
        literal(list(github_repository_ids), ARRAY(BigInteger))
    )
    elsewhere = Repository.installation_id != installation_id
    # Repository rows first, in the order of their ids (see
    # `_lock_repositories_with_open_consents`).
    await session.execute(
        select(Repository.id)
        .where(named, elsewhere)
        .order_by(Repository.id)
        .with_for_update(key_share=True)
    )
    result = await session.execute(
        update(RepoConsent)
        .where(
            RepoConsent.repository_id == Repository.id,
            RepoConsent.revoked_at.is_(None),
            named,
            elsewhere,
            RepoConsent.granted_at <= seen_at,
        )
        .values(
            revoked_at=func.greatest(now, RepoConsent.granted_at),
            revoke_reason="repository_moved",
        )
        .returning(RepoConsent.id)
    )
    return len(result.all())
