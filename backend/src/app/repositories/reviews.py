"""The reviews switch, and THE question "may this repository be reviewed?".

Two things must both hold before a pull request of a repository is
reviewed:

- an administrator switched the reviews on (``repositories.reviews_enabled``)
- the repository has a consent that counts today
  (``app.repositories.consents.active_consents``: not revoked, for the
  text that is current now, under the installation the repository is in,
  repository not removed, App neither suspended nor uninstalled)

``reviews_allowed`` is that rule, once. Every answer about it is built on
this one expression: the lists a user or an operator sees, the state a
repository's page shows, ``review_gate_for_repository``, which a job asks
before it touches a pull request, and ``review_gate_for_event``, which adds
what an event that waited needs: the same consent and the same switching on
must have been there when the event arrived (``authorization_at_receipt``
wrote them down at that moment). Nothing else reads the switch to
decide anything; the stored column alone means "somebody wanted reviews",
not "reviews may run" (after a change of the consent text it can still be
on while no consent counts).

Switching ON is refused unless GitHub has just confirmed that the user
administers the repository (a ``LiveAdminProof``, as for giving consent)
and nothing happened since GitHub was asked that the proof does not
know about: a consent of the repository ended, or an administrator
switched the reviews off. Without that rule a request that was already
on its way could switch on again what somebody just switched off.

Switching OFF needs a grant with admin and nothing else. It always
records the moment, also when the switch was off already: that moment is
what a late request to switch on is compared with.

Lock order (see ``consents._hold_repository``): the turn for this
repository, then the installation's row, then the repository's row, and
none of them is waited for behind an installation event.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import ColumnElement, ScalarSelect, and_, false, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.permissions import Permission, allows
from app.models import Installation, Repository

# The underscore names: the two modules are one piece of the data layer,
# split by subject. Whoever changes consent or the switch goes through the
# same checks and takes the same locks in the same order, so those live
# once, in ``consents``, and are not offered to anybody else.
from app.repositories.consents import (
    ConsentBusyError,
    StaleProofError,
    _hold_repository,
    _place,
    _require,
    _require_admin_grant,
    _require_nothing_since,
    _require_proof,
    _require_same_place,
    _take_turns,
    active_consent_for_grant,
    consent_at_receipt,
    consent_ended_since,
    repositories_with_consent,
)
from app.repositories.context import (
    LiveAdminProof,
    RepoGrant,
    SystemContext,
    require_grant,
)


class ReviewGate(StrEnum):
    """The answer of the gate, and if it is a no, which half is missing."""

    ALLOWED = "allowed"
    # No consent that counts today. Whatever the switch says.
    NO_CONSENT = "no_consent"
    # There is a consent, and nobody switched the reviews on.
    SWITCHED_OFF = "switched_off"


@dataclass(frozen=True)
class EventGate:
    """The gate's answer for one event, and whose repository it is about.

    All three values come from one statement, so they belong together:
    ``installation_id`` is the installation the repository belonged to when
    the answer was given. Our ids, not GitHub's.
    """

    repository_id: int
    installation_id: int
    gate: ReviewGate


@dataclass(frozen=True)
class ReceivedEvent:
    """What was recorded about an event when it arrived, all of it final:
    the moment, and what was authorized for its repository then.

    ``None`` = nothing was. There is no default: whoever asks about an
    event has to say what its record says.
    """

    received_at: datetime
    authorized_consent_id: int | None
    authorized_switch_on_number: int | None


def authorization_at_receipt(
    current_version: str, *, github_installation_id: int, github_repository_id: int
) -> tuple[ScalarSelect[int], ScalarSelect[int]]:
    """The snapshot for an arriving event, as two expressions for the INSERT
    that records it: the id of the consent that counts for the repository,
    and the number of the switching on in effect. NULL where there is none.

    Being part of that INSERT is the point. One statement sees one state of
    the database, and only what is committed. So "was it authorized when
    the event was recorded?" is answered by PostgreSQL, not by comparing
    the clocks of two computers, and the event and the answer are stored
    together or not at all. No lock is taken.
    """
    switch_on = (
        select(Repository.reviews_switch_on_number)
        .join(Installation, Installation.id == Repository.installation_id)
        .where(
            Repository.github_repository_id == github_repository_id,
            Installation.github_installation_id == github_installation_id,
            reviews_allowed(current_version),
        )
        .scalar_subquery()
    )
    consent = consent_at_receipt(
        current_version,
        github_installation_id=github_installation_id,
        github_repository_id=github_repository_id,
    )
    return consent, switch_on


def _has_consent(
    current_version: str, event: ReceivedEvent | None = None
) -> ColumnElement[bool]:
    if event is None:
        return Repository.id.in_(repositories_with_consent(current_version))
    if event.authorized_consent_id is None:
        return false()
    # The very consent of the snapshot, still counting. Its age is checked
    # too, although a consent that was committed when the event was recorded
    # is older than the event: two ways to be right are cheap here.
    return Repository.id.in_(
        repositories_with_consent(
            current_version,
            granted_before=event.received_at,
            consent_id=event.authorized_consent_id,
        )
    )


def _switched_on(event: ReceivedEvent | None) -> ColumnElement[bool]:
    if event is None:
        return Repository.reviews_enabled.is_(True)
    if event.authorized_switch_on_number is None:
        return false()
    # On now, and never off since the event arrived: switching on again
    # would have given it the next number.
    return and_(
        Repository.reviews_enabled,
        Repository.reviews_switch_on_number == event.authorized_switch_on_number,
    )


def reviews_allowed(
    current_version: str | None, *, event: ReceivedEvent | None = None
) -> ColumnElement[bool]:
    """THE gate, as a condition on a ``repositories`` row: the switch is on
    AND a consent counts for the text that is current now.

    ``None`` = the caller does not know which text is current. Then no
    consent counts and the answer is no, for every repository.

    ``event``: both must also be the ones that were in effect when this
    event arrived.
    """
    if current_version is None:
        return false()
    return and_(
        _switched_on(event),
        _has_consent(current_version, event),
    )


def _answer(*, has_consent: bool, allowed: bool) -> ReviewGate:
    """Consent first: without one, nothing is said about the switch."""
    if not has_consent:
        return ReviewGate.NO_CONSENT
    return ReviewGate.ALLOWED if allowed else ReviewGate.SWITCHED_OFF


async def review_gate_for_repository(
    session: AsyncSession,
    ctx: SystemContext,
    repository_id: int,
    *,
    current_version: str,
) -> ReviewGate:
    """Asked by the system before anything is done with a pull request.

    A repository CodeSage does not know has no consent.
    """
    _require(ctx)
    found = await session.execute(
        select(
            reviews_allowed(current_version).label("allowed"),
            _has_consent(current_version).label("has_consent"),
        ).where(Repository.id == repository_id)
    )
    row = found.one_or_none()
    if row is None:
        return ReviewGate.NO_CONSENT
    return _answer(has_consent=row.has_consent, allowed=row.allowed)


async def review_gate_for_event(
    session: AsyncSession,
    ctx: SystemContext,
    *,
    github_installation_id: int,
    github_repository_id: int,
    event: ReceivedEvent,
    current_version: str,
) -> EventGate | None:
    """The same gate for a webhook event that may have waited since it
    arrived.

    Consent and switch have to be there at BOTH moments: when the event
    arrived and now, and without a gap. ``event`` is what the delivery's row
    recorded at its first arrival (``authorization_at_receipt``):

    - the consent of that moment must still count. Withdrawing closes a
      consent for good and consenting again makes a new one with another
      id, so a consent given while the event was waiting covers nothing.
    - the switch must be on, and still from that same switching on. Off and
      on again is a new number.

    A redelivery and a retry change none of it. An event without a snapshot
    was not authorized, whatever holds today.

    ``None``: CodeSage knows no such repository under this installation NOW
    (GitHub's ids, as the event names them). An event sent before a
    transfer names the former installation and finds nothing.

    One statement, so one snapshot: the repository, its installation and
    the answer cannot come from different moments. It takes NO lock: a pull
    request event never makes a withdrawal wait, or fail with "try again".
    What was committed before this statement is seen; a withdrawal that is
    committed right after it is not.

    So ``ALLOWED`` is true for this moment only. It is never stored, and
    whoever is about to call GitHub or OpenAI because of it must ask this
    gate again, right before that call.
    """
    _require(ctx)
    # Not only for the type checker: without a moment the consent's age
    # would not be looked at, and every consent of today would do.
    if type(event) is not ReceivedEvent:
        raise TypeError("the gate needs what was recorded at receipt")
    if type(event.received_at) is not datetime or event.received_at.tzinfo is None:
        raise ValueError("the gate needs the moment the event was received")
    found = await session.execute(
        select(
            Repository.id,
            Repository.installation_id,
            reviews_allowed(current_version, event=event).label("allowed"),
            _has_consent(current_version, event).label("has_consent"),
        )
        .join(Installation, Installation.id == Repository.installation_id)
        .where(
            Repository.github_repository_id == github_repository_id,
            Installation.github_installation_id == github_installation_id,
        )
    )
    row = found.one_or_none()
    if row is None:
        return None
    return EventGate(
        repository_id=row.id,
        installation_id=row.installation_id,
        gate=_answer(has_consent=row.has_consent, allowed=row.allowed),
    )


async def reviews_allowed_for_grant(
    session: AsyncSession, ctx: RepoGrant, *, current_version: str
) -> bool:
    """The same gate for the grant's repository. Any permission will do:
    who may see the repository may know whether it is reviewed."""
    grant = require_grant(session, ctx)
    found = await session.execute(
        select(reviews_allowed(current_version)).where(
            Repository.id == grant.repository_id
        )
    )
    return found.scalar_one_or_none() is True


async def enable_reviews(
    session: AsyncSession,
    ctx: RepoGrant,
    *,
    proof: LiveAdminProof,
    current_version: str,
    now: datetime,
) -> bool | None:
    """The grant's user switches the reviews of the grant's repository on.

    ``True``: they are on. ``False``: the repository has no consent that
    counts for ``current_version``; nothing was written. ``None``: the
    user's access no longer holds; nothing was written.

    ``ConsentBusyError``: an installation event is changing the repository
    at this moment. ``StaleProofError``: GitHub's answer cannot be used,
    because of what it is or because of what happened since. Nothing was
    written in either case.
    """
    grant = _require_admin_grant(session, ctx)
    checked = _require_proof(grant, proof, now)
    await _take_turns(session, grant.repository_id)
    installation = await session.execute(
        select(Installation.id)
        .join(Repository, Repository.installation_id == Installation.id)
        .where(Repository.id == grant.repository_id)
        .with_for_update(read=True, skip_locked=True, of=Installation)
    )
    if installation.first() is None:
        raise ConsentBusyError("the repository is being changed right now")
    await _hold_repository(session, grant.repository_id)

    place = (await session.execute(_place(grant))).one_or_none()
    if place is None or not allows(place.permission, Permission.ADMIN):
        return None
    _require_same_place(checked, place)
    _require_nothing_since(checked, place)
    # Unlike giving consent, a consent that was REPLACED since the question
    # counts too: a new text was accepted, and switching on after that is
    # a decision of its own, to be made with the new text on the table.
    if await consent_ended_since(session, grant, checked.asked_at):
        raise StaleProofError("a consent ended after GitHub was asked")
    # ">=": at the very same moment, the switching off wins.
    switched_off_since = await session.execute(
        select(Repository.id).where(
            Repository.id == grant.repository_id,
            Repository.reviews_disabled_at >= checked.asked_at,
        )
    )
    if switched_off_since.first() is not None:
        raise StaleProofError("the reviews were switched off after GitHub was asked")

    consent = await active_consent_for_grant(
        session, grant, current_version=current_version
    )
    if consent is None:
        return False
    await session.execute(
        update(Repository)
        .where(Repository.id == grant.repository_id)
        .values(reviews_enabled=True, updated_at=func.now())
    )
    return True


async def disable_reviews(
    session: AsyncSession, ctx: RepoGrant, *, now: datetime
) -> None:
    """The grant's user switches the reviews of the grant's repository off.

    Needs no proof: switching off only ever stops processing. The moment
    is recorded even if the switch was off already (see the module text).

    ``ConsentBusyError``: an installation event is changing the repository
    at this moment; nothing was written.
    """
    grant = _require_admin_grant(session, ctx)
    await _take_turns(session, grant.repository_id)
    await _hold_repository(session, grant.repository_id)
    await session.execute(
        update(Repository)
        .where(Repository.id == grant.repository_id)
        .values(
            reviews_enabled=False,
            # Never moves backwards. GREATEST ignores a NULL.
            reviews_disabled_at=func.greatest(now, Repository.reviews_disabled_at),
            updated_at=func.now(),
        )
    )
