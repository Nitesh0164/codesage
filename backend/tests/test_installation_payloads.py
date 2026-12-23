"""The payload models: what counts as a usable GitHub payload. No database."""

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError

from app.github.webhook_payloads import (
    AuthorizationEvent,
    InstallationEvent,
    InstallationRepositoriesEvent,
)
from app.repositories.context import SystemContext
from app.repositories.installations import EventClock
from support.installations import (
    REPO_A,
    REPO_NAME_MARKER,
    at,
    installation_payload,
    repositories_payload,
)


def test_installation_event_keeps_what_codesage_needs() -> None:
    payload = installation_payload("created", at(1), (REPO_A,), selection="all")

    event = InstallationEvent.model_validate(payload)

    assert event.installation.id == 4242
    assert event.installation.account.type == "User"
    assert event.installation.repository_selection == "all"
    assert event.installation.updated_at == at(1)
    assert event.installation.suspended_at is None
    (repository,) = event.repositories
    assert (repository.id, repository.private) == (REPO_A, True)


def test_fields_codesage_does_not_use_are_dropped() -> None:
    payload = installation_payload("created", at(1))
    payload["installation"]["access_tokens_url"] = "https://example.invalid/tokens"
    payload["sender"] = {"login": "someone"}

    event = InstallationEvent.model_validate(payload)

    assert "permissions" not in event.installation.model_dump()
    assert "access_tokens_url" not in event.installation.model_dump()
    assert "sender" not in event.model_dump()


def test_missing_repository_lists_mean_no_repositories() -> None:
    payload = repositories_payload("added", at(1))
    del payload["repositories_added"]
    del payload["repositories_removed"]

    event = InstallationRepositoriesEvent.model_validate(payload)

    assert event.repositories_added == ()
    assert event.repositories_removed == ()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-01T12:01:00Z", at(1)),
        ("2026-12-01T05:01:00.000-07:00", at(1)),
        (int(at(1).timestamp()), at(1)),
    ],
)
def test_githubs_timestamp_formats_are_all_read_as_the_same_moment(
    value: Any, expected: datetime
) -> None:
    payload = installation_payload("created", at(1))
    payload["installation"]["updated_at"] = value

    event = InstallationEvent.model_validate(payload)

    assert event.installation.updated_at == expected
    assert event.installation.updated_at.utcoffset() is not None


def test_validation_error_names_the_field_and_hides_the_value() -> None:
    payload = installation_payload("created", at(1), (REPO_A,))
    payload["repositories"][0]["private"] = REPO_NAME_MARKER

    with pytest.raises(ValidationError) as caught:
        InstallationEvent.model_validate(payload)

    message = str(caught.value)
    assert "repositories.0.private" in message
    assert REPO_NAME_MARKER not in message


def test_payload_models_cannot_be_changed_after_validation() -> None:
    event = AuthorizationEvent.model_validate({"sender": {"id": 7}})

    with pytest.raises(ValidationError):
        event.sender.id = 8


# --- The event clock -----------------------------------------------------------


def test_clock_compares_githubs_time_first_then_the_arrival() -> None:
    early, late = at(1), at(2)

    assert EventClock(early, late) < EventClock(late, early)
    assert EventClock(early, early) < EventClock(early, late)
    assert EventClock(early, late) == EventClock(early, late)


def test_clock_compares_moments_not_time_zones() -> None:
    utc = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    same_moment = datetime(2026, 12, 1, 5, 0, tzinfo=timezone(timedelta(hours=-7)))

    assert EventClock(utc, utc) == EventClock(same_moment, same_moment)


# --- On whose behalf ------------------------------------------------------------


def test_system_context_needs_a_reason() -> None:
    assert SystemContext("github_webhook").reason == "github_webhook"
    with pytest.raises(ValueError, match="reason"):
        SystemContext("  ")
