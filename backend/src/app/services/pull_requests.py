"""What happens to a `pull_request` event: may it be reviewed at all?

This handler never reviews anything. It asks the consent gate about the
event, then the quota of the account, and writes down the answer:

    1. another action than the four below    "ignored_action"
    2. the payload has the wrong shape       "invalid_payload"
    3. the gate, one SELECT:
         repository unknown, or no longer
         in the event's installation         "skipped_no_consent", no run
         no consent that counts              "skipped_no_consent", one run
         consent, but reviews switched off   "skipped_reviews_off", one run
         allowed, and the account has
         reviews left                        "queued", one run
         allowed, and it has none            "quota_blocked", one run

The words are the delivery's result; a "run" is a row in ``review_runs``.
A repository CodeSage cannot place gets no run, because a run belongs to a
repository and to the installation it was recorded under.

Which consent counts for an event
---------------------------------
The one that was in effect when the event was RECEIVED, if it still is NOW.
The same goes for the reviews switch. Both were written down by the INSERT
that recorded the delivery and never change after it, also not by a
redelivery or a retry. The gate gets them from there: an event that waited
while the consent was withdrawn and given again, or while the reviews were
off and on again, is not covered by what is new. See
``app.repositories.reviews.review_gate_for_event``.

"Allowed" is an answer for this moment only
-------------------------------------------
A queued run is no permission. Whoever later fetches a diff from GitHub or
sends code to OpenAI must ask the gate again right before doing so, with
the same record of the arrival: a consent can end at any time.

Transaction
-----------
The caller (``app.services.webhook_processing``) owns the transaction and
commits the run together with the "processed" mark of the delivery. This
module never commits. The gate locks no repository and no consent, so pull
request events never make somebody who withdraws consent wait.

No calls
--------
The intake is given the version of the consent text and the default quota,
and nothing else: no GitHub client, no token cache, no Redis, no settings. It
has nothing it could call anybody with. The comment about a blocked run is a job
of its own, queued after the COMMIT (``app.jobs.webhooks``).
"""

from enum import StrEnum
from typing import Any

import structlog
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.github.webhook_events import WebhookEnvelope
from app.github.webhook_payloads import PullRequestEvent
from app.models import ReviewRunStatus
from app.repositories.budget_reserve import database_now
from app.repositories.context import SystemContext
from app.repositories.review_runs import record_skipped_run
from app.repositories.reviews import (
    ReceivedEvent,
    ReviewGate,
    review_gate_for_event,
)
from app.services.review_quota import QuotaDefaults, accept_run

log = structlog.get_logger(__name__)

INTAKE = SystemContext("pull_request_intake")

# The actions after which there is new code to look at. Everything else
# (closed, labeled, assigned, edited, ...) changes no code.
REVIEW_ACTIONS = frozenset({"opened", "synchronize", "reopened", "ready_for_review"})


class IntakeResult(StrEnum):
    IGNORED_ACTION = "ignored_action"
    INVALID_PAYLOAD = "invalid_payload"
    SKIPPED_NO_CONSENT = "skipped_no_consent"
    SKIPPED_REVIEWS_OFF = "skipped_reviews_off"
    # It may be reviewed. The pipeline that does it is Phase 5 and 6.
    QUEUED = "queued"
    # It may be reviewed, but the account has used up its reviews.
    QUOTA_BLOCKED = "quota_blocked"


class PullRequestIntake:
    def __init__(self, *, text_version: str, quota: QuotaDefaults) -> None:
        # The only version for which a consent counts.
        self._text_version = text_version
        self._quota = quota

    async def on_pull_request(
        self, session: AsyncSession, envelope: WebhookEnvelope, payload: dict[str, Any]
    ) -> str:
        if envelope.action not in REVIEW_ACTIONS:
            log.info(
                "webhook_action_ignored",
                delivery_id=envelope.delivery_id,
                github_event=envelope.event,
                action=envelope.action,
            )
            return IntakeResult.IGNORED_ACTION
        event = _validate(payload, envelope)
        if event is None:
            return IntakeResult.INVALID_PAYLOAD

        received = ReceivedEvent(
            received_at=envelope.received_at,
            authorized_consent_id=envelope.authorized_consent_id,
            authorized_switch_on_number=envelope.authorized_switch_on_number,
        )
        found = await review_gate_for_event(
            session,
            INTAKE,
            github_installation_id=event.installation.id,
            github_repository_id=event.repository.id,
            event=received,
            current_version=self._text_version,
        )
        if found is None:
            return IntakeResult.SKIPPED_NO_CONSENT
        if found.gate is ReviewGate.ALLOWED:
            accepted = await accept_run(
                session,
                INTAKE,
                repository_id=found.repository_id,
                installation_id=found.installation_id,
                delivery_id=envelope.delivery_id,
                pull_request_number=event.number,
                event=received,
                defaults=self._quota,
                now=await database_now(session, INTAKE),
            )
            if accepted.status is ReviewRunStatus.QUOTA_BLOCKED:
                return IntakeResult.QUOTA_BLOCKED
            return IntakeResult.QUEUED
        # Only "switched off" is told apart. Whatever else the gate may
        # answer one day is treated as "no consent", never as a yes.
        if found.gate is ReviewGate.SWITCHED_OFF:
            status = ReviewRunStatus.SKIPPED_REVIEWS_OFF
            result = IntakeResult.SKIPPED_REVIEWS_OFF
        else:
            status = ReviewRunStatus.SKIPPED_NO_CONSENT
            result = IntakeResult.SKIPPED_NO_CONSENT
        # Both ids come from the gate's own SELECT, so the run is filed
        # under the installation the answer was about. If this delivery
        # has a run already, that one stays as it is.
        await record_skipped_run(
            session,
            INTAKE,
            repository_id=found.repository_id,
            installation_id=found.installation_id,
            delivery_id=envelope.delivery_id,
            pull_request_number=event.number,
            status=status,
            event_received_at=envelope.received_at,
        )
        return result


def _validate(
    payload: dict[str, Any], envelope: WebhookEnvelope
) -> PullRequestEvent | None:
    try:
        return PullRequestEvent.model_validate(payload)
    except ValidationError as exc:
        # Field names only, e.g. "repository.id". Never values.
        errors = exc.errors(include_input=False, include_url=False)
        names = sorted({".".join(str(part) for part in e["loc"]) for e in errors})
        log.warning(
            "webhook_payload_invalid",
            delivery_id=envelope.delivery_id,
            github_event=envelope.event,
            action=envelope.action,
            error_count=exc.error_count(),
            invalid_fields=names,
        )
        return None
