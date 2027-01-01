"""``may_process_run``: asked before every outside call for a review run."""

from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.models import Repository, ReviewRun, ReviewRunStatus
from app.repositories.context import SystemContext
from app.repositories.review_intake import notice_target
from app.repositories.review_runs import may_process_run
from app.services.consents import RequestRecord
from support.accounts import SessionFactory
from support.authz import TwoTenants, two_tenants
from support.installations import (
    OTHER_INSTALLATION_ID,
    REPO_A,
    at,
    installation_payload,
    repositories_payload,
)
from support.installations import envelope as installation_envelope

pytestmark = pytest.mark.db

SYSTEM = SystemContext("test")
ACTIVE = {ReviewRunStatus.QUEUED, ReviewRunStatus.RUNNING}


@pytest.fixture
async def t(session_factory: SessionFactory) -> TwoTenants:
    t = await two_tenants(session_factory)
    await t.world.consent().give(t.alice, t.repo_a, accepted_version="v1")
    await t.world.consent().enable_reviews(t.alice, t.repo_a)
    t.world.clock.advance(seconds=1)
    return t


async def _run(
    t: TwoTenants, status: ReviewRunStatus = ReviewRunStatus.QUEUED, **changes: object
) -> int:
    """A run with the snapshot an event of this moment would have."""
    async with t.world.factory() as session, session.begin():
        repository = await session.get_one(Repository, t.repo_a)
        consent = await session.scalar(
            text("SELECT id FROM repo_consents WHERE revoked_at IS NULL")
        )
        values: dict[str, object] = {
            "repository_id": t.repo_a,
            "installation_id": repository.installation_id,
            "delivery_id": f"delivery-{status}",
            "pull_request_number": 1,
            "status": status,
            "event_received_at": t.world.clock(),
            "authorized_consent_id": consent,
            "authorized_switch_on_number": repository.reviews_switch_on_number,
            "end_reason": "too_old" if status in ("failed", "not_reviewed") else None,
        }
        run = ReviewRun(**(values | changes))
        session.add(run)
        await session.flush()
        return run.id


async def _ask(
    t: TwoTenants, run_id: int, *, repository_id: int | None = None, text: str = "v1"
) -> bool:
    async with t.world.factory() as session:
        return await may_process_run(
            session,
            SYSTEM,
            run_id=run_id,
            repository_id=repository_id or t.repo_a,
            current_version=text,
        )


@pytest.mark.parametrize("status", list(ReviewRunStatus))
async def test_only_a_run_that_is_still_wanted(
    t: TwoTenants, status: ReviewRunStatus
) -> None:
    assert await _ask(t, await _run(t, status)) is (status in ACTIVE)


async def test_an_unknown_run_or_another_repository(t: TwoTenants) -> None:
    run_id = await _run(t)
    assert not await _ask(t, run_id + 1)
    assert not await _ask(t, run_id, repository_id=t.repo_a + 1)
    assert not await _ask(t, run_id, text="v2")


async def _withdraw(t: TwoTenants) -> None:
    request = RequestRecord(method="DELETE", route="/x", request_id="request-0001")
    await t.world.consent().withdraw(t.alice, t.repo_a, request=request)


async def _consent_again(t: TwoTenants) -> None:
    await _withdraw(t)
    t.world.clock.advance(seconds=1)
    await t.world.consent().give(t.alice, t.repo_a, accepted_version="v1")
    await t.world.consent().enable_reviews(t.alice, t.repo_a)


async def _off(t: TwoTenants) -> None:
    await t.world.consent().disable_reviews(t.alice, t.repo_a)


async def _off_and_on(t: TwoTenants) -> None:
    await _off(t)
    t.world.clock.advance(seconds=1)
    await t.world.consent().enable_reviews(t.alice, t.repo_a)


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


async def _transfer(t: TwoTenants) -> None:
    other = OTHER_INSTALLATION_ID
    await t.world.events().on_installation_repositories(
        installation_envelope(
            "installation_repositories", "added", at(5), installation_id=other
        ),
        repositories_payload("added", at(5), REPO_A, installation_id=other),
    )


@pytest.mark.parametrize(
    "happening",
    [_withdraw, _consent_again, _off, _off_and_on, _remove, _suspend, _transfer],
)
async def test_whatever_ends_the_authorization_ends_the_run(
    t: TwoTenants, happening: Callable[[TwoTenants], Awaitable[None]]
) -> None:
    run_id = await _run(t)
    assert await _ask(t, run_id)

    await happening(t)

    assert not await _ask(t, run_id)


async def _of_bob(t: TwoTenants) -> Repository:
    async with t.world.factory() as session:
        return await session.get_one(Repository, t.repo_c)


async def test_a_run_of_another_repository_is_none_of_this_one(t: TwoTenants) -> None:
    """Even with a snapshot that would be right for this one."""
    run_id = await _run(t, repository_id=t.repo_c)
    assert not await _ask(t, run_id)


async def test_a_run_from_another_installation_does_not_go_on(t: TwoTenants) -> None:
    elsewhere = (await _of_bob(t)).installation_id
    assert not await _ask(t, await _run(t, installation_id=elsewhere))


async def test_nor_is_there_a_comment_about_it(t: TwoTenants) -> None:
    blocked = ReviewRunStatus.QUOTA_BLOCKED
    here = await _run(t, blocked)
    elsewhere = await _run(
        t,
        blocked,
        delivery_id="another",
        installation_id=(await _of_bob(t)).installation_id,
    )
    async with t.world.factory() as session:
        found = [
            await notice_target(session, SYSTEM, run_id, current_version="v1")
            for run_id in (here, elsewhere)
        ]
    assert found[0] is not None
    assert found[1] is None


async def test_a_consent_from_after_the_event_covers_nothing(t: TwoTenants) -> None:
    early = t.world.clock() - timedelta(hours=1)
    assert not await _ask(t, await _run(t, event_received_at=early))


@pytest.mark.parametrize(
    "missing", ["authorized_consent_id", "authorized_switch_on_number"]
)
@pytest.mark.parametrize("status", [*ACTIVE, ReviewRunStatus.QUOTA_BLOCKED])
async def test_there_is_no_review_without_an_authorization(
    t: TwoTenants, status: ReviewRunStatus, missing: str
) -> None:
    with pytest.raises(IntegrityError, match="a_review_was_authorized"):
        await _run(t, status, **{missing: None})


@pytest.mark.parametrize(
    "change",
    [
        "repository_id = repository_id + 1",
        "installation_id = installation_id + 1",
        "delivery_id = 'other'",
        "pull_request_number = 2",
        "event_received_at = now()",
        "authorized_consent_id = 999",
        "authorized_switch_on_number = 999",
    ],
)
async def test_where_a_run_comes_from_is_final(t: TwoTenants, change: str) -> None:
    await _run(t)
    async with t.world.factory() as session:
        with pytest.raises(IntegrityError, match="is final"):
            await session.execute(text(f"UPDATE review_runs SET {change}"))  # noqa: S608


async def test_its_state_may_change(t: TwoTenants) -> None:
    run_id = await _run(t)
    async with t.world.factory() as session, session.begin():
        await session.execute(text("UPDATE review_runs SET status = 'running'"))
    assert await _ask(t, run_id)
