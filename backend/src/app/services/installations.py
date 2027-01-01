"""Keeps `installations` and `repositories` in step with GitHub.

GitHub tells us through webhooks when the App is installed, suspended or
uninstalled and when repositories are added or removed. Each method below
handles one kind of event, inside the transaction it is given:

    1. validate the payload (wrong shape -> nothing is stored)
    2. lock the installation's row and apply the event
    3. drop the installation's cached GitHub tokens when the event changed
       what those tokens may do

The caller (``app.services.webhook_processing``) owns the transaction and
commits it together with the "processed" mark of the delivery. If anything
here fails, including step 3, nothing of the event is stored and the
delivery is tried again.

Three rules make this safe against duplicates, late and reordered events:

- Uninstalled is final. No later event revives an uninstalled row.
- Every change carries a clock (see ``app.repositories.installations``).
  A change that is not newer than what is stored is "stale" and ignored, so
  running the same event twice changes nothing the second time.
- An event never switches ``reviews_enabled`` or ``sandbox_approved`` on.
- News that comes too late to change a row still counts for what had been
  agreed before it. A repository that was gone in between, and an
  installation that was suspended in between, have lost their consents and
  their sandbox approval, in whatever order the events reach us.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any, TypeVar

import structlog
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import Clock, utc_now
from app.github.token_cache import InstallationTokenCache
from app.github.webhook_events import WebhookEnvelope
from app.github.webhook_payloads import (
    AuthorizationEvent,
    InstallationData,
    InstallationEvent,
    InstallationRepositoriesEvent,
    RepositoryData,
    RepositoryEvent,
    SenderEvent,
)
from app.models import Installation
from app.repositories import consents, repo_access, users
from app.repositories.context import SystemContext
from app.repositories.installations import (
    EventClock,
    InstallationSnapshot,
    RepositorySnapshot,
    apply_repository_access,
    end_agreements,
    lock_installation,
    remove_all_repositories,
)
from app.services.revocation import end_github_access
from app.services.visibility import record_private, record_public

log = structlog.get_logger(__name__)

WEBHOOK = SystemContext("github_webhook")

INSTALLATION_ACTIONS = frozenset(
    {"created", "deleted", "suspend", "unsuspend", "new_permissions_accepted"}
)
REPOSITORY_ACTIONS = frozenset({"added", "removed"})
AUTHORIZATION_ACTIONS = frozenset({"revoked"})
VISIBILITY_ACTIONS = frozenset({"publicized", "privatized"})

# After these, a token issued earlier is dead at GitHub (uninstalled,
# suspended) or was issued with permissions that have changed.
TOKEN_INVALIDATING_ACTIONS = frozenset(
    {"deleted", "suspend", "new_permissions_accepted"}
)

# After these, somebody may see MORE than before. Whoever caused the event
# is synced soon, so they do not wait for the next regular sync. Events
# that take access away need no sync: the rows are deleted right here.
ACCESS_GRANTING_ACTIONS = frozenset(
    {"created", "unsuspend", "new_permissions_accepted", "added"}
)

_Model = TypeVar("_Model", bound=BaseModel)


class SyncResult(StrEnum):
    APPLIED = "applied"
    # Not newer than what is stored (a duplicate or a late event).
    STALE = "stale"
    # The installation was uninstalled earlier; that is final.
    UNINSTALLED = "uninstalled"
    IGNORED_ACTION = "ignored_action"
    INVALID_PAYLOAD = "invalid_payload"
    # Nothing to store yet, the event was only noted in the log.
    RECORDED = "recorded"


class InstallationSyncService:
    def __init__(
        self, token_cache: InstallationTokenCache, clock: Clock = utc_now
    ) -> None:
        self._tokens = token_cache
        self._clock = clock

    async def on_installation(
        self, session: AsyncSession, envelope: WebhookEnvelope, payload: dict[str, Any]
    ) -> SyncResult:
        action = envelope.action
        if action not in INSTALLATION_ACTIONS:
            return _ignored(envelope)
        event = _validate(InstallationEvent, payload, envelope)
        if event is None:
            return SyncResult.INVALID_PAYLOAD
        data = event.installation
        clock = EventClock(data.updated_at, envelope.received_at)
        now = self._clock()
        changed = 0

        # Before the installation is locked: users first, installations
        # second, everywhere (see users.lock_user).
        await _request_sender_sync(session, action, payload, now)
        row, created = await lock_installation(session, WEBHOOK, _snapshot(data))
        if row.uninstalled_at is not None:
            # Final. Not even a newer "created" changes it: GitHub gives a
            # re-installation a new id, so this one never comes back.
            result = SyncResult.STALE if action == "deleted" else SyncResult.UNINSTALLED
        elif action == "deleted":
            row.uninstalled_at = now
            changed = await remove_all_repositories(session, WEBHOOK, row, now)
            result = SyncResult.APPLIED
        else:
            _refresh_account(row, data)
            if action == "created":
                changed = await apply_repository_access(
                    session,
                    WEBHOOK,
                    row,
                    _repositories(event.repositories),
                    granted=True,
                    clock=clock,
                    now=now,
                )
                result = SyncResult.APPLIED if created or changed else SyncResult.STALE
            elif action == "suspend":
                result = _suspend(row, data, clock, now)
            elif action == "unsuspend":
                result = _unsuspend(row, clock)
            else:  # new_permissions_accepted
                result = SyncResult.APPLIED

        # For duplicates and stale events too: it only ever deletes rows
        # that must not exist. Suspended or uninstalled: nobody keeps
        # access through this installation.
        access_removed = await repo_access.delete_installation_access(
            session,
            WEBHOOK,
            row.id,
            all_repositories=(
                row.uninstalled_at is not None or row.suspended_at is not None
            ),
        )
        # After the access rows on purpose, see `_end_consents`.
        consents_ended = await _end_consents(session, row, now)
        approvals_ended = 0
        if action == "suspend" or (
            action == "unsuspend" and result is SyncResult.APPLIED
        ):
            ended = await _end_what_was_agreed_before_a_suspension_ended(
                session, row, now
            )
            consents_ended += ended[0]
            approvals_ended = ended[1]
        elif action in ("created", "deleted"):
            ended = await _end_what_was_agreed_elsewhere(
                session, row, event.repositories, envelope, now
            )
            consents_ended += ended[0]
            approvals_ended = ended[1]
        dropped = (
            await self._drop_tokens(session, data.id)
            if action in TOKEN_INVALIDATING_ACTIONS
            else None
        )
        _log_result(
            envelope,
            result,
            changed,
            dropped,
            access_removed,
            consents_ended,
            approvals_ended,
        )
        return result

    async def on_installation_repositories(
        self, session: AsyncSession, envelope: WebhookEnvelope, payload: dict[str, Any]
    ) -> SyncResult:
        if envelope.action not in REPOSITORY_ACTIONS:
            return _ignored(envelope)
        event = _validate(InstallationRepositoriesEvent, payload, envelope)
        if event is None:
            return SyncResult.INVALID_PAYLOAD
        data = event.installation
        clock = EventClock(data.updated_at, envelope.received_at)
        now = self._clock()
        changed = 0

        # Only an event that adds something can let somebody see more.
        await _request_sender_sync(
            session, "added" if event.repositories_added else None, payload, now
        )
        row, _ = await lock_installation(session, WEBHOOK, _snapshot(data))
        if row.uninstalled_at is not None:
            result = SyncResult.UNINSTALLED
        else:
            _refresh_account(row, data)
            # Both lists are applied whatever the action says; the removals
            # come last, so if a repository were in both lists it would end
            # up removed.
            for items, granted in (
                (event.repositories_added, True),
                (event.repositories_removed, False),
            ):
                changed += await apply_repository_access(
                    session,
                    WEBHOOK,
                    row,
                    _repositories(items),
                    granted=granted,
                    clock=clock,
                    now=now,
                )
            result = SyncResult.APPLIED if changed else SyncResult.STALE

        # Removed repositories lose their access rows, for every user and
        # in this same transaction.
        access_removed = await repo_access.delete_installation_access(
            session,
            WEBHOOK,
            row.id,
            all_repositories=(
                row.uninstalled_at is not None or row.suspended_at is not None
            ),
        )
        consents_ended = await _end_consents(session, row, now)
        elsewhere_ended, approvals_ended = await _end_what_was_agreed_elsewhere(
            session,
            row,
            event.repositories_added + event.repositories_removed,
            envelope,
            now,
        )
        consents_ended += elsewhere_ended
        if event.repositories_removed:
            # Also when the event is too late to remove anything: they were
            # gone. (Consents from before the return ended when it was
            # applied, see `end_invalid_consents`.)
            approvals_ended += await end_agreements(
                session,
                WEBHOOK,
                row,
                until=None,
                only=[item.id for item in event.repositories_removed],
            )
        # The set of repositories changed: a token issued for specific
        # repositories may name one that is gone.
        dropped = await self._drop_tokens(session, data.id)
        _log_result(
            envelope,
            result,
            changed,
            dropped,
            access_removed,
            consents_ended,
            approvals_ended,
        )
        return result

    async def on_repository(
        self, session: AsyncSession, envelope: WebhookEnvelope, payload: dict[str, Any]
    ) -> SyncResult:
        """Everybody may read a repository now, or not any more.

        Public: its tests never run again, and the approval for that ends. Private:
        only that is stored, an administrator has to approve it again.

        This event can get lost or be late. So it is not what keeps the code of a
        public repository out of the sandbox: GitHub is asked before every run.
        """
        if envelope.action not in VISIBILITY_ACTIONS:
            return _ignored(envelope)
        event = _validate(RepositoryEvent, payload, envelope)
        if event is None:
            return SyncResult.INVALID_PAYLOAD
        is_private = envelope.action == "privatized"
        if event.repository.private is not is_private:
            # The action says one thing and the repository another.
            log.warning(
                "webhook_payload_contradicts_itself",
                delivery_id=envelope.delivery_id,
                github_event=envelope.event,
                action=envelope.action,
            )
            return SyncResult.INVALID_PAYLOAD
        clock = EventClock(event.repository.updated_at, envelope.received_at)
        if is_private:
            changed = await record_private(
                session,
                WEBHOOK,
                github_installation_id=event.installation.id,
                github_repository_id=event.repository.id,
                clock=clock,
            )
        else:
            changed = await record_public(
                session,
                WEBHOOK,
                github_installation_id=event.installation.id,
                github_repository_id=event.repository.id,
                clock=clock,
                reference=envelope.delivery_id,
                now=self._clock(),
            )
        result = SyncResult.APPLIED if changed else SyncResult.STALE
        log.info(
            "repository_visibility",
            delivery_id=envelope.delivery_id,
            action=envelope.action,
            installation_id=envelope.installation_id,
            result=result.value,
        )
        return result

    async def _drop_tokens(self, session: AsyncSession, installation_id: int) -> int:
        """Forget the installation's cached tokens, inside the transaction.

        For duplicates and stale events too: dropping a cache entry is
        always safe, the next caller simply asks GitHub for a new token.

        Dropping BEFORE the commit means the cache and the database cannot
        drift apart: if the cache cannot be reached, this raises, the whole
        event is rolled back and the delivery is tried again. Dropping a
        moment early does no harm, because GitHub has already made the
        change itself and refuses or narrows tokens accordingly.
        """
        # Send the pending changes to the database first, so that an error
        # there surfaces before the cache is touched.
        await session.flush()
        return await self._tokens.delete_installation(installation_id)

    async def on_authorization(
        self, session: AsyncSession, envelope: WebhookEnvelope, payload: dict[str, Any]
    ) -> SyncResult:
        """A user revoked their own authorization of the App at GitHub.

        GitHub rejects that user's tokens from then on, so CodeSage can no
        longer ask what they may see. In this transaction (the same one
        that marks the delivery as processed) their stored tokens and
        access rows are deleted and their login sessions are ended; see
        ``app.services.revocation``.

        Late deliveries: the event carries no time of its own, so the time
        it first ARRIVED here is used. If the user signed in after that,
        they have authorized the App again since, and the old event must
        not end the new authorization: it is stale. Running the same
        delivery twice finds nothing left to end the second time.
        """
        if envelope.action not in AUTHORIZATION_ACTIONS:
            return _ignored(envelope)
        event = _validate(AuthorizationEvent, payload, envelope)
        if event is None:
            return SyncResult.INVALID_PAYLOAD
        removed = ended_logins = 0
        user = await users.lock_user_by_github_id(session, WEBHOOK, event.sender.id)
        if user is None:
            # This account never signed in to CodeSage: nothing to end.
            result = SyncResult.RECORDED
        elif user.last_login_at > envelope.received_at:
            result = SyncResult.STALE
        else:
            ended = await end_github_access(
                session,
                WEBHOOK,
                user.user_id,
                self._clock(),
                logins_until=envelope.received_at,
            )
            removed, ended_logins = ended.repositories_removed, ended.logins_ended
            result = SyncResult.APPLIED if ended.changed_anything else SyncResult.STALE
        # Ids and counts. No account name, no token.
        log.info(
            "github_authorization_revoked",
            delivery_id=envelope.delivery_id,
            sender_id=event.sender.id,
            result=result.value,
            repositories_removed=removed,
            logins_ended=ended_logins,
        )
        return result


def _snapshot(data: InstallationData) -> InstallationSnapshot:
    return InstallationSnapshot(
        github_installation_id=data.id,
        account_id=data.account.id,
        account_login=data.account.login,
        account_type=data.account.type,
        repository_selection=data.repository_selection,
        github_updated_at=data.updated_at,
    )


def _repositories(items: tuple[RepositoryData, ...]) -> list[RepositorySnapshot]:
    return [
        RepositorySnapshot(
            github_repository_id=item.id, full_name=item.full_name, private=item.private
        )
        for item in items
    ]


def _refresh_account(row: Installation, data: InstallationData) -> None:
    """Take over account name and repository selection, unless older."""
    if data.updated_at < row.github_updated_at:
        return
    row.account_id = data.account.id
    row.account_login = data.account.login
    row.account_type = data.account.type
    row.repository_selection = data.repository_selection
    row.github_updated_at = data.updated_at


def _suspension_clock(row: Installation) -> EventClock | None:
    if row.suspension_github_at is None or row.suspension_received_at is None:
        return None
    return EventClock(row.suspension_github_at, row.suspension_received_at)


def _set_suspension_clock(row: Installation, clock: EventClock) -> None:
    row.suspension_github_at = clock.github_at
    row.suspension_received_at = clock.received_at


def _suspend(
    row: Installation, data: InstallationData, clock: EventClock, now: datetime
) -> SyncResult:
    stored = _suspension_clock(row)
    if stored is not None and (
        clock < stored or (clock == stored and row.suspended_at is not None)
    ):
        return SyncResult.STALE
    # Taking access away wins a tie: an equal clock still suspends.
    row.suspended_at = data.suspended_at or now
    _set_suspension_clock(row, clock)
    return SyncResult.APPLIED


def _unsuspend(row: Installation, clock: EventClock) -> SyncResult:
    stored = _suspension_clock(row)
    # Giving access back needs a strictly newer clock.
    if stored is not None and clock <= stored:
        return SyncResult.STALE
    row.suspended_at = None
    # Remembered even if the row was not suspended, so that an older
    # "suspend" arriving later is recognised as stale.
    _set_suspension_clock(row, clock)
    return SyncResult.APPLIED


def _validate(
    model: type[_Model], payload: dict[str, Any], envelope: WebhookEnvelope
) -> _Model | None:
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        # Field names only, e.g. "installation.updated_at". Never values.
        errors = exc.errors(include_input=False, include_url=False)
        names = sorted({".".join(str(part) for part in e["loc"]) for e in errors})
        log.warning(
            "webhook_payload_invalid",
            delivery_id=envelope.delivery_id,
            github_event=envelope.event,
            action=envelope.action,
            error_count=exc.error_count(),
            invalid_fields=names[:10],
        )
        return None


def _ignored(envelope: WebhookEnvelope) -> SyncResult:
    log.info(
        "webhook_action_ignored",
        delivery_id=envelope.delivery_id,
        github_event=envelope.event,
        action=envelope.action,
    )
    return SyncResult.IGNORED_ACTION


async def _request_sender_sync(
    session: AsyncSession, action: str | None, payload: dict[str, Any], now: datetime
) -> None:
    """Ask for an access sync of the account that caused the event.

    Read leniently and apart from the event's own model: an event with a
    missing or odd ``sender`` is still a valid installation event.
    """
    if action not in ACCESS_GRANTING_ACTIONS:
        return
    try:
        sender_id = SenderEvent.model_validate(payload).sender.id
    except ValidationError:
        return
    # Changes nothing if that account never signed in to CodeSage.
    await users.request_access_sync(session, WEBHOOK, sender_id, now)


async def _end_consents(session: AsyncSession, row: Installation, now: datetime) -> int:
    """End the consents this installation's events made invalid.

    A removed or transferred repository and a suspended or uninstalled
    App end the consent for good: it is revoked, not paused. A repository
    that comes back, and an installation whose suspension is lifted,
    start without one. Runs for duplicates and stale events
    too; it only ever ends what must not count.

    Called last, after the repositories were changed. Somebody who is
    giving consent at this very moment holds a shared lock on the
    repository's row and on the installation's row, so this event waited
    for their commit before it changed either; this statement starts
    afterwards, sees their consent and ends it. And once this event holds
    those rows, a new consent is refused until it is through.
    """
    return await consents.end_invalid_consents(session, WEBHOOK, row.id, now=now)


async def _end_what_was_agreed_before_a_suspension_ended(
    session: AsyncSession, row: Installation, now: datetime
) -> tuple[int, int]:
    """After a "suspend", and after an "unsuspend" that was applied. Returns
    (consents ended, sandbox approvals ended).

    Deliveries can overtake each other, and one can get lost. An "unsuspend"
    proves that the App was suspended, also if we never heard of it; and a
    "suspend" that arrives after it changes nothing on the installation (it
    IS unsuspended), yet the suspension happened. A suspension ends consent
    for good: everything that was agreed before the newest of the two was
    received is ended here. What was agreed after it stays.

    When a "suspend" was applied, or the App is uninstalled, the sweep has
    ended every open consent already. The moment is recorded all the same:
    an answer of GitHub from before it is worth nothing after it.
    """
    newest = _suspension_clock(row)
    if newest is None:  # uninstalled before any suspension was heard of
        return 0, await end_agreements(session, WEBHOOK, row, until=None)
    ended = await consents.end_consents_given_until(
        session, WEBHOOK, row.id, newest.received_at, now=now
    )
    approvals = await end_agreements(session, WEBHOOK, row, until=newest.received_at)
    return ended, approvals


async def _end_what_was_agreed_elsewhere(
    session: AsyncSession,
    row: Installation,
    named: tuple[RepositoryData, ...],
    envelope: WebhookEnvelope,
    now: datetime,
) -> tuple[int, int]:
    """News of this installation about repositories that belong to another
    one. Returns (consents ended, sandbox approvals ended).

    Transfer away and back: A had the repository, B got it, A has it again,
    and an event of B is the last to reach us, or the only one. It moves
    nothing, so the sweep above sees a repository that never left A. But
    whether it says "added", "removed" or "uninstalled", it proves that the
    repository was B's, and that ends consent and approval for good. If the
    event was applied, the repository is B's now and this finds nothing.
    """
    ids = [item.id for item in named]
    if not ids:
        return 0, 0
    ended = await consents.end_consents_of_repositories_seen_elsewhere(
        session, WEBHOOK, row.id, ids, seen_at=envelope.received_at, now=now
    )
    approvals = await end_agreements(
        session, WEBHOOK, row, until=envelope.received_at, only=ids, elsewhere=True
    )
    return ended, approvals


def _log_result(
    envelope: WebhookEnvelope,
    result: SyncResult,
    changed: int,
    dropped: int | None,
    access_removed: int = 0,
    consents_ended: int = 0,
    approvals_ended: int = 0,
) -> None:
    # Ids, names of events and counts. No account or repository names.
    log.info(
        "installation_sync",
        delivery_id=envelope.delivery_id,
        github_event=envelope.event,
        action=envelope.action,
        installation_id=envelope.installation_id,
        result=result.value,
        repositories_changed=changed,
        cache_entries_dropped=dropped,
        access_rows_removed=access_removed,
        consents_ended=consents_ended,
        sandbox_approvals_ended=approvals_ended,
    )
