"""A `pull_request` event: what is recorded of it, and that nobody is called.

The first half needs no database: stand-ins take the place of the data
functions, so it shows what the handler decides and what it passes on. The
second half sends recorded deliveries through the real processor, the real
gate and the real tables, in the world of ``support.authz.two_tenants``:

    installation 4242: repositories 701, 702     installation 5151: 703
    ALICE: 701 admin, 702 read                   BOB: 703 write
"""

import ast
import inspect
import io
import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import respx
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import configure_logging
from app.github.webhook_payloads import PullRequestEvent
from app.jobs import worker as worker_module
from app.jobs.quota_notice import QUOTA_NOTICE
from app.jobs.webhooks import PROCESSOR
from app.models import ReviewRun, ReviewRunStatus
from app.models.review_run import COUNTED
from app.repositories.context import SystemContext
from app.repositories.reviews import EventGate, ReceivedEvent, ReviewGate
from app.services import pull_requests
from app.services.consents import RequestRecord
from app.services.installations import InstallationSyncService
from app.services.pull_requests import PullRequestIntake
from app.services.review_quota import Accepted, QuotaDefaults
from app.services.webhook_processing import (
    ProcessOutcome,
    WebhookProcessor,
    build_handlers,
)
from support.accounts import SessionFactory
from support.authz import TwoTenants, two_tenants
from support.deliveries import LEAK_MARKER, T0, delivery, envelope, record
from support.installations import (
    INSTALLATION_ID,
    OTHER_INSTALLATION_ID,
    REPO_A,
    RecordingTokenCache,
    at,
    installation_payload,
    installation_row,
    repositories_payload,
)
from support.installations import envelope as installation_envelope

SettingsFactory = Callable[..., Settings]
Happening = Callable[[TwoTenants], Awaitable[None]]

SOURCE_DIR = Path(__file__).resolve().parents[1] / "src" / "app"

REVIEWED_ACTIONS = ["opened", "synchronize", "reopened", "ready_for_review"]
# Every other action GitHub documents for this event, one it does not, and
# a delivery whose action was not usable at all.
OTHER_ACTIONS = [
    "assigned",
    "auto_merge_disabled",
    "auto_merge_enabled",
    "closed",
    "converted_to_draft",
    "demilestoned",
    "dequeued",
    "edited",
    "enqueued",
    "labeled",
    "locked",
    "milestoned",
    "review_request_removed",
    "review_requested",
    "unassigned",
    "unlabeled",
    "unlocked",
    "invented",
    None,
]

ID = "delivery-0001"
QUOTA = QuotaDefaults(reviews_per_day=10, reviews_per_month=30)
NUMBER = 17


def _payload(
    installation_id: int = INSTALLATION_ID, repository_id: int = REPO_A
) -> dict[str, Any]:
    """What GitHub sends, shortened. Every text in it is the leak marker."""
    return {
        "action": "opened",
        "number": NUMBER,
        "installation": {"id": installation_id, "node_id": LEAK_MARKER},
        "repository": {"id": repository_id, "full_name": LEAK_MARKER},
        "pull_request": {
            "title": LEAK_MARKER,
            "user": {"login": LEAK_MARKER},
            "head": {"ref": LEAK_MARKER, "sha": LEAK_MARKER},
        },
    }


# --- The payload ----------------------------------------------------------------


def test_only_three_numbers_are_read_from_the_payload() -> None:
    event = PullRequestEvent.model_validate(_payload())

    assert event.model_dump() == {
        "installation": {"id": INSTALLATION_ID},
        "repository": {"id": REPO_A},
        "number": NUMBER,
    }


@pytest.mark.parametrize("number", [1, 2**31 - 1])
def test_smallest_and_largest_pull_request_number_are_accepted(number: int) -> None:
    event = PullRequestEvent.model_validate({**_payload(), "number": number})

    assert event.number == number


@pytest.mark.parametrize("number", [0, -1, 2**31, "17", 17.0, True, None])
def test_a_number_that_is_none_is_refused(number: object) -> None:
    with pytest.raises(ValidationError) as caught:
        PullRequestEvent.model_validate({**_payload(), "number": number})

    assert "input_value" not in str(caught.value)


# --- The handler, with stand-ins for the data layer --------------------------------


class Data:
    """Stands in for the gate and for the table of runs."""

    def __init__(self) -> None:
        self.answer: EventGate | None = None
        self.questions: list[dict[str, Any]] = []
        self.runs: list[dict[str, Any]] = []
        self.inserted = True
        self.accepted: list[dict[str, Any]] = []
        self.outcome = Accepted(1, ReviewRunStatus.QUEUED, created=True)

    def gate(self, gate: ReviewGate) -> None:
        # Ids unlike GitHub's, to see which ones the run is given.
        self.answer = EventGate(repository_id=31, installation_id=41, gate=gate)

    async def ask(self, session: Any, ctx: Any, **arguments: Any) -> EventGate | None:
        self.questions.append({"session": session, "ctx": ctx, **arguments})
        return self.answer

    async def record(self, session: Any, ctx: Any, **arguments: Any) -> bool:
        self.runs.append({"session": session, "ctx": ctx, **arguments})
        return self.inserted

    async def accept(self, session: Any, ctx: Any, **arguments: Any) -> Accepted:
        self.accepted.append({"session": session, "ctx": ctx, **arguments})
        return self.outcome

    async def now(self, session: Any, ctx: Any) -> datetime:
        assert (session, ctx) == (SESSION, pull_requests.INTAKE)
        return DATABASE_NOW


@pytest.fixture
def data(monkeypatch: pytest.MonkeyPatch) -> Data:
    stand_in = Data()
    monkeypatch.setattr(pull_requests, "review_gate_for_event", stand_in.ask)
    monkeypatch.setattr(pull_requests, "record_skipped_run", stand_in.record)
    monkeypatch.setattr(pull_requests, "accept_run", stand_in.accept)
    monkeypatch.setattr(pull_requests, "database_now", stand_in.now)
    return stand_in


# The handler only hands the session on.
SESSION: AsyncSession = object()  # type: ignore[assignment]
# Unlike the time of the event and unlike today.
DATABASE_NOW = at(90)


async def _handle(
    payload: dict[str, Any] | None = None, *, action: str | None = "opened"
) -> str:
    return await PullRequestIntake(text_version="v1", quota=QUOTA).on_pull_request(
        SESSION, envelope(ID, action=action), _payload() if payload is None else payload
    )


@pytest.mark.parametrize("action", REVIEWED_ACTIONS)
async def test_an_action_that_brings_code_is_put_to_the_gate(
    data: Data, action: str
) -> None:
    data.gate(ReviewGate.NO_CONSENT)

    assert await _handle(action=action) == "skipped_no_consent"

    assert len(data.questions) == 1
    assert len(data.runs) == 1


@pytest.mark.parametrize("action", OTHER_ACTIONS)
async def test_any_other_action_is_ignored_before_anything_is_read(
    data: Data, action: str | None
) -> None:
    data.gate(ReviewGate.NO_CONSENT)

    # The payload is broken too: it is not even looked at.
    assert await _handle({}, action=action) == "ignored_action"

    assert data.questions == []
    assert data.runs == []


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"installation": None}, "installation"),
        ({"installation": {}}, "installation.id"),
        ({"installation": {"id": LEAK_MARKER}}, "installation.id"),
        ({"installation": {"id": 0}}, "installation.id"),
        ({"installation": {"id": 2**63}}, "installation.id"),
        ({"repository": LEAK_MARKER}, "repository"),
        ({"repository": {"full_name": LEAK_MARKER}}, "repository.id"),
        ({"repository": {"id": True}}, "repository.id"),
        ({"repository": {"id": [LEAK_MARKER]}}, "repository.id"),
        ({"number": LEAK_MARKER}, "number"),
        ({"number": 0}, "number"),
        ({"number": 2**31}, "number"),
    ],
)
async def test_a_malformed_payload_is_named_by_field_and_never_quoted(
    data: Data, change: dict[str, Any], field: str
) -> None:
    buffer = io.StringIO()
    configure_logging("DEBUG", "json", stream=buffer)

    assert await _handle({**_payload(), **change}) == "invalid_payload"

    assert data.questions == []
    assert data.runs == []
    (line,) = [json.loads(line) for line in buffer.getvalue().splitlines()]
    assert line["event"] == "webhook_payload_invalid"
    assert line["invalid_fields"] == [field]
    assert line["delivery_id"] == ID
    assert LEAK_MARKER not in buffer.getvalue()


@pytest.mark.parametrize("field", ["installation", "repository", "number"])
async def test_a_payload_without_one_of_the_three_is_invalid(
    data: Data, field: str
) -> None:
    payload = _payload()
    del payload[field]

    assert await _handle(payload) == "invalid_payload"
    assert data.questions == []


@pytest.mark.parametrize(
    ("gate", "result", "status"),
    [
        (
            ReviewGate.NO_CONSENT,
            "skipped_no_consent",
            ReviewRunStatus.SKIPPED_NO_CONSENT,
        ),
        (
            ReviewGate.SWITCHED_OFF,
            "skipped_reviews_off",
            ReviewRunStatus.SKIPPED_REVIEWS_OFF,
        ),
        # Not a skipped run: see the tests of the quota below.
        (ReviewGate.ALLOWED, "queued", None),
    ],
)
async def test_each_answer_of_the_gate_has_its_result_and_its_run(
    data: Data, gate: ReviewGate, result: str, status: ReviewRunStatus | None
) -> None:
    data.gate(gate)

    assert await _handle() == result

    assert [run["status"] for run in data.runs] == ([] if status is None else [status])
    assert len(data.accepted) == (1 if gate is ReviewGate.ALLOWED else 0)


async def test_an_allowed_event_is_accepted_with_what_the_gate_was_asked(
    data: Data,
) -> None:
    data.gate(ReviewGate.ALLOWED)
    label = envelope(ID).model_copy(
        update={"authorized_consent_id": 51, "authorized_switch_on_number": 3}
    )

    await PullRequestIntake(text_version="v1", quota=QUOTA).on_pull_request(
        SESSION, label, _payload()
    )

    # Never the account: it is looked up from the installation.
    assert data.accepted == [
        {
            "session": SESSION,
            "ctx": pull_requests.INTAKE,
            "repository_id": 31,
            "installation_id": 41,
            "delivery_id": ID,
            "pull_request_number": NUMBER,
            "event": ReceivedEvent(T0, 51, 3),
            "defaults": QUOTA,
            "now": DATABASE_NOW,
        }
    ]
    assert data.questions[0]["event"] == ReceivedEvent(T0, 51, 3)


@pytest.mark.parametrize("status", sorted(COUNTED | {ReviewRunStatus.QUOTA_BLOCKED}))
@pytest.mark.parametrize("created", [True, False])
async def test_the_result_says_whether_the_account_had_a_review_left(
    data: Data, status: ReviewRunStatus, created: bool
) -> None:
    data.gate(ReviewGate.ALLOWED)
    data.outcome = Accepted(1, status, created=created)

    blocked = status is ReviewRunStatus.QUOTA_BLOCKED
    assert await _handle() == ("quota_blocked" if blocked else "queued")


def test_the_gate_has_no_answer_this_file_does_not_know() -> None:
    # A new answer needs a decision here and in the handler.
    assert set(ReviewGate) == {
        ReviewGate.ALLOWED,
        ReviewGate.NO_CONSENT,
        ReviewGate.SWITCHED_OFF,
    }


async def test_a_repository_that_cannot_be_placed_gets_no_run(data: Data) -> None:
    data.answer = None

    assert await _handle() == "skipped_no_consent"

    assert data.runs == []


async def test_the_gate_is_asked_about_the_event_as_it_was_received(
    data: Data,
) -> None:
    data.gate(ReviewGate.NO_CONSENT)

    await _handle()

    # T0 is the time in the delivery's record, far from today's clock.
    assert data.questions == [
        {
            "session": SESSION,
            "ctx": pull_requests.INTAKE,
            "github_installation_id": INSTALLATION_ID,
            "github_repository_id": REPO_A,
            "event": ReceivedEvent(T0, None, None),
            "current_version": "v1",
        }
    ]
    assert type(pull_requests.INTAKE) is SystemContext


async def test_the_run_is_filed_under_the_ids_the_gate_answered_with(
    data: Data,
) -> None:
    data.gate(ReviewGate.SWITCHED_OFF)

    await _handle()

    assert data.runs == [
        {
            "session": SESSION,
            "ctx": pull_requests.INTAKE,
            "repository_id": 31,
            "installation_id": 41,
            "delivery_id": ID,
            "pull_request_number": NUMBER,
            "status": ReviewRunStatus.SKIPPED_REVIEWS_OFF,
            "event_received_at": T0,
        }
    ]


async def test_a_run_that_exists_already_changes_nothing_about_the_result(
    data: Data,
) -> None:
    data.gate(ReviewGate.NO_CONSENT)
    data.inserted = False

    assert await _handle() == "skipped_no_consent"


# --- How it is built ---------------------------------------------------------------


def _imports(relative: str) -> set[str]:
    tree = ast.parse((SOURCE_DIR / relative).read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import would slip past this test"
            names.add(node.module or "")
    return names


def test_the_intake_imports_nothing_it_could_call_anybody_with() -> None:
    # The whole list, so that anything new has to be added here on purpose.
    assert _imports("services/pull_requests.py") == {
        "enum",
        "typing",
        "structlog",
        "pydantic",
        "sqlalchemy.ext.asyncio",
        "app.github.webhook_events",
        "app.github.webhook_payloads",
        "app.models",
        # Only the time of the transaction.
        "app.repositories.budget_reserve",
        "app.repositories.context",
        "app.repositories.review_runs",
        "app.repositories.reviews",
        "app.services.review_quota",
    }


@pytest.mark.parametrize(
    "relative",
    [
        "services/pull_requests.py",
        "services/review_quota.py",
        "repositories/account_quotas.py",
        "repositories/budget_reserve.py",
        "repositories/review_intake.py",
        "github/webhook_events.py",
        "github/webhook_payloads.py",
        "repositories/reviews.py",
        "repositories/review_runs.py",
    ],
)
def test_nothing_on_the_way_can_open_a_connection_of_its_own(relative: str) -> None:
    for name in _imports(relative):
        assert name.split(".")[0] not in {
            "arq",
            "docker",
            "githubkit",
            "httpx",
            "openai",
            "redis",
            "requests",
            "socket",
            "urllib",
        }, name
        assert not name.startswith("app.llm"), name
        if name.startswith("app.github"):
            assert name in {"app.github.webhook_events", "app.github.webhook_payloads"}


def test_the_intake_is_given_the_text_version_and_the_quota_only() -> None:
    parameters = inspect.signature(PullRequestIntake).parameters

    assert list(parameters) == ["text_version", "quota"]
    for parameter in parameters.values():
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
        assert parameter.default is inspect.Parameter.empty
    assert vars(PullRequestIntake(text_version="v1", quota=QUOTA)) == {
        "_text_version": "v1",
        "_quota": QUOTA,
    }


def test_the_intake_never_commits_and_has_no_clock() -> None:
    source = (SOURCE_DIR / "services/pull_requests.py").read_text(encoding="utf-8")

    for forbidden in (".commit(", ".rollback(", ".begin(", "utc_now", "datetime"):
        assert forbidden not in source, forbidden


async def test_the_worker_gives_the_intake_the_current_text_version_and_the_quota(
    make_settings: SettingsFactory,
) -> None:
    settings = make_settings(quota_reviews_per_day=2, quota_reviews_per_month=5)
    ctx: dict[str, Any] = {"settings": settings, "redis": None}

    await worker_module.startup(ctx)
    try:
        handler = ctx[PROCESSOR]._handlers["pull_request"]
        assert isinstance(handler.__self__, PullRequestIntake)
        assert vars(handler.__self__) == {
            "_text_version": "v1",
            "_quota": QuotaDefaults(reviews_per_day=2, reviews_per_month=5),
        }
        # No GitHub App in these settings: nobody who could comment.
        assert ctx[QUOTA_NOTICE] is None
    finally:
        await worker_module.shutdown(ctx)


async def test_a_text_version_nobody_registered_stops_the_worker_at_startup(
    make_settings: SettingsFactory,
) -> None:
    # Past the validation of the settings, which refuses it as well.
    settings = make_settings().model_copy(update={"consent_text_version": "v999"})
    ctx: dict[str, Any] = {"settings": settings, "redis": None}

    with pytest.raises(ValueError, match="no consent text"):
        await worker_module.startup(ctx)

    # Before anything was built.
    assert set(ctx) == {"settings", "redis"}


# --- Through the processor, on the real tables -------------------------------------


@pytest.fixture
async def t(session_factory: SessionFactory) -> TwoTenants:
    return await two_tenants(session_factory)


async def _give(t: TwoTenants) -> None:
    await t.world.consent().give(t.alice, t.repo_a, accepted_version="v1")


async def _enable(t: TwoTenants) -> None:
    await t.world.consent().enable_reviews(t.alice, t.repo_a)


async def _withdraw(t: TwoTenants) -> None:
    request = RequestRecord(
        method="DELETE",
        route="/api/v1/repos/{repo_id}/consent",
        request_id="request-0001",
    )
    await t.world.consent().withdraw(t.alice, t.repo_a, request=request)


async def _on(t: TwoTenants) -> None:
    """Alice consents for 701 and switches its reviews on; a second passes."""
    await _give(t)
    await _enable(t)
    t.world.clock.advance(seconds=1)


async def _transfer(t: TwoTenants) -> None:
    await t.world.events().on_installation_repositories(
        installation_envelope(
            "installation_repositories",
            "added",
            at(5),
            installation_id=OTHER_INSTALLATION_ID,
        ),
        repositories_payload(
            "added", at(5), REPO_A, installation_id=OTHER_INSTALLATION_ID
        ),
    )


async def _remove(t: TwoTenants) -> None:
    await t.world.events().on_installation_repositories(
        installation_envelope("installation_repositories", "removed", at(5)),
        repositories_payload("removed", at(5), REPO_A),
    )


async def _suspend(t: TwoTenants) -> None:
    await t.world.events().on_installation(
        installation_envelope("installation", "suspend", at(5)),
        installation_payload("suspend", at(5), suspended_at=at(5)),
    )


async def _receive(
    t: TwoTenants,
    payload: dict[str, Any] | None = None,
    *,
    delivery_id: str = ID,
    action: str = "opened",
) -> datetime:
    """The API records the event now. Returns the moment."""
    content = {**(_payload() if payload is None else payload), "action": action}
    received_at = t.world.clock()
    await record(
        t.world.factory,
        delivery_id,
        json.dumps(content).encode(),
        action=action,
        installation_id=INSTALLATION_ID,
        repository_id=REPO_A,
        received_at=received_at,
    )
    return received_at


async def _process(
    t: TwoTenants, delivery_id: str = ID, *, quota: QuotaDefaults = QUOTA
) -> ProcessOutcome:
    handlers = build_handlers(
        InstallationSyncService(RecordingTokenCache(), clock=t.world.clock),
        PullRequestIntake(text_version="v1", quota=quota),
    )
    processor = WebhookProcessor(t.world.factory, handlers, clock=t.world.clock)
    return await processor.process(delivery_id)


async def _runs(t: TwoTenants) -> list[ReviewRun]:
    async with t.world.factory() as session:
        found = await session.execute(select(ReviewRun).order_by(ReviewRun.id))
        return list(found.scalars())


async def _ended_as(
    t: TwoTenants, result: str, http_mock: respx.MockRouter
) -> list[ReviewRun]:
    """The delivery is done, its payload is gone and nobody was called.
    Returns the runs."""
    row = await delivery(t.world.factory, ID)
    assert (row.status, row.result, row.attempts) == ("processed", result, 1)
    assert row.payload is None
    assert row.finished_at is not None
    assert row.error_type is None
    assert len(http_mock.calls) == 0
    return await _runs(t)


async def _installation_pk(t: TwoTenants, github_id: int = INSTALLATION_ID) -> int:
    row = await installation_row(t.world.factory, github_id)
    assert row is not None
    return row.id


async def test_without_consent_the_event_is_recorded_as_skipped(
    t: TwoTenants, http_mock: respx.MockRouter
) -> None:
    received_at = await _receive(t)
    t.world.clock.advance(seconds=30)

    assert await _process(t) is ProcessOutcome.PROCESSED

    (run,) = await _ended_as(t, "skipped_no_consent", http_mock)
    assert run.status == "skipped_no_consent"
    assert run.repository_id == t.repo_a
    assert run.installation_id == await _installation_pk(t)
    assert (run.delivery_id, run.pull_request_number) == (ID, NUMBER)
    # The time of the event, not of its processing.
    assert run.event_received_at == received_at


async def test_with_consent_and_the_switch_off_the_event_is_recorded_as_that(
    t: TwoTenants, http_mock: respx.MockRouter
) -> None:
    await _give(t)
    t.world.clock.advance(seconds=1)
    await _receive(t)

    await _process(t)

    (run,) = await _ended_as(t, "skipped_reviews_off", http_mock)
    assert run.status == "skipped_reviews_off"


@pytest.mark.parametrize(
    ("quota", "result"), [(QUOTA, "queued"), (QuotaDefaults(0, 0), "quota_blocked")]
)
async def test_an_event_that_may_be_reviewed_leaves_a_run_with_its_snapshot(
    t: TwoTenants, http_mock: respx.MockRouter, quota: QuotaDefaults, result: str
) -> None:
    await _on(t)
    received_at = await _receive(t)
    t.world.clock.advance(seconds=30)

    assert await _process(t, quota=quota) is ProcessOutcome.PROCESSED

    (run,) = await _ended_as(t, result, http_mock)
    assert run.status == result
    assert run.repository_id == t.repo_a
    assert run.installation_id == await _installation_pk(t)
    assert (run.delivery_id, run.pull_request_number) == (ID, NUMBER)
    assert run.event_received_at == received_at
    # What was in effect when the event arrived, as its delivery says.
    row = await delivery(t.world.factory, ID)
    snapshot = (row.authorized_consent_id, row.authorized_switch_on_number)
    assert None not in snapshot
    assert (run.authorized_consent_id, run.authorized_switch_on_number) == snapshot
    assert run.notice_claimed_at is None


async def test_an_ignored_action_leaves_no_run(
    t: TwoTenants, http_mock: respx.MockRouter
) -> None:
    await _receive(t, action="closed")

    await _process(t)

    assert await _ended_as(t, "ignored_action", http_mock) == []


async def test_a_malformed_event_leaves_no_run_and_is_not_retried(
    t: TwoTenants, http_mock: respx.MockRouter
) -> None:
    await _receive(t, {**_payload(), "number": "17"})

    await _process(t)

    assert await _ended_as(t, "invalid_payload", http_mock) == []


@pytest.mark.parametrize(
    ("installation_id", "repository_id"),
    [
        (INSTALLATION_ID, 999_999),
        (999_999, REPO_A),
        # Both exist, but the repository is not in this installation.
        (OTHER_INSTALLATION_ID, REPO_A),
    ],
)
async def test_a_repository_that_is_not_in_the_events_installation_gets_no_run(
    t: TwoTenants,
    http_mock: respx.MockRouter,
    installation_id: int,
    repository_id: int,
) -> None:
    # Even with everything switched on for 701 where it really is.
    await _on(t)
    await _receive(t, _payload(installation_id, repository_id))

    await _process(t)

    assert await _ended_as(t, "skipped_no_consent", http_mock) == []


async def test_a_consent_given_after_the_event_does_not_cover_it(
    t: TwoTenants, http_mock: respx.MockRouter
) -> None:
    await _receive(t)
    t.world.clock.advance(seconds=1)
    await _on(t)

    await _process(t)

    (run,) = await _ended_as(t, "skipped_no_consent", http_mock)
    assert run.status == "skipped_no_consent"


async def test_a_consent_given_at_the_very_moment_of_the_event_does_not_cover_it(
    t: TwoTenants, http_mock: respx.MockRouter
) -> None:
    await _receive(t)
    # The clock stands still: granted_at == received_at.
    await _on(t)

    await _process(t)

    assert len(await _ended_as(t, "skipped_no_consent", http_mock)) == 1


async def test_withdrawing_stops_an_event_that_was_already_waiting(
    t: TwoTenants, http_mock: respx.MockRouter
) -> None:
    await _on(t)
    await _receive(t)
    t.world.clock.advance(seconds=1)
    await _withdraw(t)

    await _process(t)

    (run,) = await _ended_as(t, "skipped_no_consent", http_mock)
    assert run.status == "skipped_no_consent"


async def test_a_new_consent_does_not_authorize_an_event_from_before_it(
    t: TwoTenants, http_mock: respx.MockRouter
) -> None:
    await _on(t)
    await _receive(t)
    t.world.clock.advance(seconds=1)
    await _withdraw(t)
    t.world.clock.advance(seconds=1)
    await _on(t)

    await _process(t)

    # Consent existed when it was received and exists now, but it is not
    # the same one: in between, somebody had said no.
    (run,) = await _ended_as(t, "skipped_no_consent", http_mock)
    assert run.status == "skipped_no_consent"

    # An event received under the new consent is allowed.
    await _receive(t, delivery_id="delivery-0002")
    await _process(t, "delivery-0002")
    second = await delivery(t.world.factory, "delivery-0002")
    assert second.result == "queued"
    assert [run.status for run in await _runs(t)] == ["skipped_no_consent", "queued"]


@pytest.mark.parametrize("happening", [_remove, _suspend])
async def test_what_ends_the_consent_stops_the_waiting_event(
    t: TwoTenants, http_mock: respx.MockRouter, happening: Happening
) -> None:
    await _on(t)
    await _receive(t)
    t.world.clock.advance(seconds=1)
    await happening(t)

    await _process(t)

    await _ended_as(t, "skipped_no_consent", http_mock)


async def test_a_removal_that_arrives_late_stops_the_waiting_event(
    t: TwoTenants, http_mock: respx.MockRouter
) -> None:
    await _on(t)
    await _receive(t)
    t.world.clock.advance(seconds=1)
    # Removed (GitHub's minute 9) and added again (minute 10), delivered
    # the other way round: the removal changes nothing on the repository,
    # and the consent from before it is gone all the same.
    for action, minute in (("added", 10), ("removed", 9)):
        await t.world.events().on_installation_repositories(
            installation_envelope("installation_repositories", action, t.world.clock()),
            repositories_payload(action, at(minute), REPO_A),
        )
        t.world.clock.advance(seconds=1)

    await _process(t)

    (run,) = await _ended_as(t, "skipped_no_consent", http_mock)
    assert run.status == "skipped_no_consent"


async def test_an_event_from_before_a_transfer_leaves_no_run_with_the_new_owner(
    t: TwoTenants, http_mock: respx.MockRouter
) -> None:
    await _on(t)
    await _receive(t)
    await _transfer(t)

    await _process(t)

    assert await _ended_as(t, "skipped_no_consent", http_mock) == []


async def test_after_a_transfer_events_are_filed_under_the_new_installation(
    t: TwoTenants, http_mock: respx.MockRouter
) -> None:
    await _on(t)
    await _transfer(t)
    await _receive(t, _payload(OTHER_INSTALLATION_ID))

    await _process(t)

    # The former owner's consent does not count for the new one.
    (run,) = await _ended_as(t, "skipped_no_consent", http_mock)
    assert run.installation_id == await _installation_pk(t, OTHER_INSTALLATION_ID)
    assert run.repository_id == t.repo_a


async def test_two_jobs_for_one_event_leave_one_run(
    t: TwoTenants, http_mock: respx.MockRouter
) -> None:
    await _receive(t)

    assert await _process(t) is ProcessOutcome.PROCESSED
    assert await _process(t) is ProcessOutcome.SKIPPED

    assert len(await _ended_as(t, "skipped_no_consent", http_mock)) == 1


async def test_each_event_of_a_pull_request_has_a_run_of_its_own(
    t: TwoTenants,
) -> None:
    for number, action in enumerate(REVIEWED_ACTIONS):
        await _receive(t, delivery_id=f"delivery-{number:04d}", action=action)
        await _process(t, f"delivery-{number:04d}")

    runs = await _runs(t)
    assert [run.delivery_id for run in runs] == [f"delivery-{n:04d}" for n in range(4)]
    assert {run.pull_request_number for run in runs} == {NUMBER}


async def test_the_logs_of_a_skipped_event_contain_ids_and_the_result_only(
    t: TwoTenants,
) -> None:
    await _receive(t)
    buffer = io.StringIO()
    configure_logging("DEBUG", "json", stream=buffer)

    await _process(t)

    logged = buffer.getvalue()
    assert '"result": "skipped_no_consent"' in logged
    assert ID in logged
    assert LEAK_MARKER not in logged
