"""Which consent text is in force (migration 0010).

A new text is put into force by a person, once, and only a newer one can
follow. A process configured with any other version is behind or ahead: it
finds no consent, can give none, and starts no review.
"""

import asyncio
import dataclasses
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.cli import activate_consent_text as cli
from app.core import consent_text
from app.core.config import Settings
from app.core.consent_text import version_number
from app.core.errors import ConsentTextNotInForceError
from app.repositories import consent_activations, consents, reviews
from app.repositories.context import SystemContext, UserContext
from app.repositories.reviews import ReviewGate
from app.services.consent_activation import Activation, ConsentTextActivator
from app.services.consents import RequestRecord
from support.accounts import SessionFactory
from support.authz import TwoTenants, two_tenants
from support.connection_guard import expecting_refusals
from support.consent import put_text_into_force
from support.database import downgrade_test_database, upgrade_test_database
from support.deliveries import delivery, record
from support.installations import INSTALLATION_ID, REPO_A, switch_on

TEST = SystemContext("consent_activation_tests")
V1, V2, V3 = "v1", "v2", "v3"
REQUEST = RequestRecord(
    method="DELETE", route="/api/v1/repos/{repo_id}/consent", request_id="request-0001"
)


@pytest.fixture(autouse=True)
def three_texts(monkeypatch: pytest.MonkeyPatch) -> None:
    v1 = consent_text.CONSENT_TEXTS[V1]
    monkeypatch.setattr(
        consent_text,
        "CONSENT_TEXTS",
        {v: dataclasses.replace(v1, version=v) for v in (V1, V2, V3)},
    )


@pytest.fixture
async def t(session_factory: SessionFactory) -> TwoTenants:
    return await two_tenants(session_factory)


async def _activated(factory: SessionFactory) -> list[int]:
    async with factory() as session:
        rows = await session.execute(
            text("SELECT version_number FROM consent_text_activations ORDER BY 1")
        )
        return list(rows.scalars())


async def _give(t: TwoTenants, version: str) -> None:
    await t.world.consent(version=version).give(
        t.alice, t.repo_a, accepted_version=version
    )
    t.world.clock.advance(seconds=1)


async def _enable(t: TwoTenants, version: str) -> None:
    await t.world.consent(version=version).enable_reviews(t.alice, t.repo_a)
    t.world.clock.advance(seconds=1)


async def _gate(t: TwoTenants, version: str) -> ReviewGate:
    async with t.world.factory() as session:
        return await reviews.review_gate_for_repository(
            session, TEST, t.repo_a, current_version=version
        )


# --- A process that is behind, or ahead -------------------------------------------


async def test_turning_the_setting_back_brings_no_consent_back(t: TwoTenants) -> None:
    """The gap this closes: v1 -> v2 -> v1, and nobody accepted v2, so the
    consents for v1 are still open."""
    await _give(t, V1)
    await _enable(t, V1)
    assert await _gate(t, V1) is ReviewGate.ALLOWED

    await put_text_into_force(t.world.factory, V2)

    for version in (V1, V2, V3):
        assert await _gate(t, version) is ReviewGate.NO_CONSENT, version
        state = await t.world.consent(version=version).state_for(t.alice, t.repo_a)
        assert (state.active, state.reviews_enabled) == (False, False), version


@pytest.mark.parametrize("configured", [V1, V3], ids=["behind", "ahead"])
async def test_nobody_consents_through_a_process_with_another_text(
    t: TwoTenants, configured: str
) -> None:
    await put_text_into_force(t.world.factory, V2)
    await _give(t, V2)
    await _enable(t, V2)

    with pytest.raises(ConsentTextNotInForceError) as refused:
        await _give(t, configured)

    assert (refused.value.status_code, refused.value.code) == (
        503,
        "consent_text_not_in_force",
    )
    # The consent that counts was not touched, nor was the switch.
    assert await _gate(t, V2) is ReviewGate.ALLOWED
    async with t.world.factory() as session:
        rows = await session.execute(
            text("SELECT consent_text_version, revoked_at FROM repo_consents")
        )
        assert [tuple(row) for row in rows] == [(V2, None)]


async def test_withdrawing_works_on_every_process(t: TwoTenants) -> None:
    await _give(t, V1)
    await put_text_into_force(t.world.factory, V2)

    # v3 is configured here, v2 is in force, the consent is for v1.
    await t.world.consent(version=V3).withdraw(t.alice, t.repo_a, request=REQUEST)

    async with t.world.factory() as session:
        rows = await session.execute(text("SELECT revoke_reason FROM repo_consents"))
        assert list(rows.scalars()) == ["user"]


async def test_the_snapshot_of_an_event_asks_for_the_text_in_force(
    t: TwoTenants,
) -> None:
    await _give(t, V1)
    await _enable(t, V1)
    await record(t.world.factory, "before-0001", **_FOR_A)
    await put_text_into_force(t.world.factory, V2)
    await record(t.world.factory, "after-00001", **_FOR_A)

    before = await delivery(t.world.factory, "before-0001")
    after = await delivery(t.world.factory, "after-00001")
    assert before.authorized_consent_id is not None
    assert (after.authorized_consent_id, after.authorized_switch_on_number) == (
        None,
        None,
    )


_FOR_A: dict[str, Any] = {"installation_id": INSTALLATION_ID, "repository_id": REPO_A}


async def test_without_any_activation_nothing_counts(t: TwoTenants) -> None:
    await _give(t, V1)
    await _enable(t, V1)
    # Only TRUNCATE gets past the trigger; no code of the app does that.
    await t.world.execute("TRUNCATE consent_text_activations")

    assert await _gate(t, V1) is ReviewGate.NO_CONSENT
    with pytest.raises(ConsentTextNotInForceError):
        await _give(t, V1)


@pytest.mark.parametrize("version", ["", "1", "latest", "v0", "v01", "V1", "v1 "])
def test_what_is_no_version_is_never_in_force(version: str) -> None:
    assert version_number(version) is None
    assert str(consent_activations.is_in_force(version)) == "false"


# --- The database's own rules -----------------------------------------------------

_CONSENT = (
    "INSERT INTO repo_consents (repository_id, installation_id, granted_by_user_id, "
    "granted_by_github_user_id, consent_text_version, granted_at) "
    "SELECT r.id, r.installation_id, u.id, u.github_user_id, :version, now() "
    "FROM repositories r, users u WHERE r.id = :repo AND u.id = :user"
)


@pytest.mark.parametrize("version", [V1, V3])
async def test_the_database_refuses_a_consent_for_another_text(
    t: TwoTenants, version: str
) -> None:
    # An older release that knows nothing of activations writes like this.
    await put_text_into_force(t.world.factory, V2)
    values = {"repo": t.repo_a, "user": t.alice.user_id}

    async with t.world.factory() as session:
        with pytest.raises(IntegrityError, match="not the consent text in force"):
            await session.execute(text(_CONSENT), {"version": version, **values})

    await t.world.execute(_CONSENT, version=V2, **values)


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("UPDATE consent_text_activations SET version_number = 9", "append-only"),
        ("UPDATE consent_text_activations SET activated_at = now()", "append-only"),
        ("DELETE FROM consent_text_activations", "append-only"),
        (
            "INSERT INTO consent_text_activations (version_number) VALUES (1)",
            "only a newer text can follow",
        ),
        (
            "INSERT INTO consent_text_activations (version_number) VALUES (10000)",
            "version_number_range",
        ),
    ],
)
async def test_activations_are_append_only_and_move_forward(
    session_factory: SessionFactory, statement: str, message: str
) -> None:
    await put_text_into_force(session_factory, V2)

    async with session_factory() as session:
        with pytest.raises(DBAPIError, match=message):
            await session.execute(text(statement))

    assert await _activated(session_factory) == [1, 2]


# --- Activating -------------------------------------------------------------------


async def test_a_text_is_activated_once_and_an_older_one_never_again(
    session_factory: SessionFactory,
) -> None:
    second = ConsentTextActivator(session_factory, configured_version=V2)
    assert not (await second.status()).agree

    assert await second.activate(V2) is Activation.ACTIVATED
    assert await second.activate(V2) is Activation.ALREADY_IN_FORCE
    assert (await second.status()).agree

    first = ConsentTextActivator(session_factory, configured_version=V1)
    assert await first.activate(V1) is Activation.TOO_OLD
    assert await _activated(session_factory) == [1, 2]


@pytest.mark.parametrize("version", [V1, V3, "v02", "2", "", "latest"])
async def test_only_the_configured_text_can_be_activated(
    session_factory: SessionFactory, version: str
) -> None:
    activator = ConsentTextActivator(session_factory, configured_version=V2)

    assert await activator.activate(version) is Activation.NOT_CONFIGURED
    assert await _activated(session_factory) == [1]


async def test_a_text_that_does_not_exist_cannot_be_configured(
    session_factory: SessionFactory,
) -> None:
    with pytest.raises(ValueError):
        ConsentTextActivator(session_factory, configured_version="v9")


async def test_two_activations_at_the_same_moment_activate_once(
    committing_sessions: SessionFactory,
) -> None:
    activator = ConsentTextActivator(committing_sessions, configured_version=V2)

    answers = await asyncio.wait_for(
        asyncio.gather(*[activator.activate(V2) for _ in range(4)]), 20
    )

    assert sorted(answers) == sorted(
        [Activation.ACTIVATED] + [Activation.ALREADY_IN_FORCE] * 3
    )
    assert await _activated(committing_sessions) == [1, 2]


@pytest.mark.parametrize(
    "ctx", [None, "system", UserContext(1)], ids=["nothing", "text", "user"]
)
async def test_only_the_system_reads_and_writes_activations(ctx: Any) -> None:
    session: Any = None
    with pytest.raises(TypeError, match="a SystemContext is required"):
        await consent_activations.activate(session, ctx, 2)
    with pytest.raises(TypeError, match="a SystemContext is required"):
        await consent_activations.newest_activated_number(session, ctx)


async def _consents(t: TwoTenants) -> list[tuple[str, str | None]]:
    async with t.world.factory() as session:
        rows = await session.execute(
            text(
                "SELECT consent_text_version, revoke_reason FROM repo_consents "
                "ORDER BY id"
            )
        )
        return [(row[0], row[1]) for row in rows]


async def test_activating_ends_the_consents_for_older_texts(t: TwoTenants) -> None:
    """A process of an older release compares a consent with its own setting
    and nothing else. So there must be nothing left for it to find."""
    await _give(t, V1)
    await _enable(t, V1)

    await ConsentTextActivator(
        t.world.factory, configured_version=V2, clock=t.world.clock
    ).activate(V2)

    assert await _consents(t) == [(V1, "superseded")]
    async with t.world.factory() as session:
        on = await session.execute(
            text("SELECT bool_or(reviews_enabled) FROM repositories")
        )
        assert on.scalar_one() is False
    # Doing it again ends nothing that was given for the new text.
    await _give(t, V2)
    await ConsentTextActivator(
        t.world.factory, configured_version=V2, clock=t.world.clock
    ).activate(V2)
    assert await _consents(t) == [(V1, "superseded"), (V2, None)]


async def test_an_activation_waits_for_a_consent_under_way_and_ends_it(
    committing_sessions: SessionFactory,
) -> None:
    t = await two_tenants(committing_sessions)
    async with committing_sessions() as session, session.begin():
        # An older release: a plain INSERT, not committed yet.
        await session.execute(
            text(_CONSENT),
            {"version": V1, "repo": t.repo_a, "user": t.alice.user_id},
        )
        activation = asyncio.create_task(
            ConsentTextActivator(committing_sessions, configured_version=V2).activate(
                V2
            )
        )
        _, waiting = await asyncio.wait({activation}, timeout=0.6)
        assert waiting

    assert await asyncio.wait_for(activation, 10) is Activation.ACTIVATED
    assert await _consents(t) == [(V1, "superseded")]


async def test_a_consent_waits_for_an_activation_under_way_and_is_refused(
    committing_sessions: SessionFactory,
) -> None:
    t = await two_tenants(committing_sessions)
    async with committing_sessions() as session, session.begin():
        await consent_activations.lock_for_activation(session, TEST)
        giving = asyncio.create_task(_give(t, V1))
        _, waiting = await asyncio.wait({giving}, timeout=0.6)
        assert waiting
        # Questions do not wait.
        assert await asyncio.wait_for(_gate(t, V1), 5) is ReviewGate.NO_CONSENT
        await consent_activations.activate(session, TEST, 2)

    with pytest.raises(ConsentTextNotInForceError):
        await asyncio.wait_for(giving, 10)
    assert await _consents(t) == []


# --- The command ------------------------------------------------------------------


async def test_the_command_shows_and_activates(
    make_settings: Callable[..., Settings], committing_sessions: SessionFactory
) -> None:
    async def run(configured: str, version: str | None) -> tuple[int, str]:
        lines: list[str] = []
        code = await cli.run(
            make_settings(consent_text_version=configured), version, lines.append
        )
        return code, "\n".join(lines)

    assert await run(V1, None) == (0, "configured: v1\nin force:   v1")
    code, shown = await run(V2, None)
    assert code == 2 and "no consent counts" in shown
    assert await _activated(committing_sessions) == [1]
    code, shown = await run(V1, V2)
    assert code == 2 and "names another version" in shown
    code, shown = await run(V2, V2)
    assert code == 0 and shown.startswith("Activated.")
    code, shown = await run(V2, V2)
    assert code == 0 and "in force already" in shown
    code, shown = await run(V1, V1)
    assert code == 2 and "never comes back" in shown
    assert await _activated(committing_sessions) == [1, 2]


async def test_the_command_without_a_database_says_so(
    make_settings: Callable[..., Settings],
) -> None:
    lines: list[str] = []
    settings = make_settings(postgres_port=1)

    with expecting_refusals(as_outage=True):
        code = await cli.run(settings, None, lines.append)

    assert code == 3
    assert settings.postgres_password.get_secret_value() not in "\n".join(lines)


def test_the_command_takes_one_version_and_valid_settings(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> Settings:
        return Settings(app_env="marker-of-a-value")

    monkeypatch.setattr(cli, "get_settings", broken)
    for arguments, expected in ((["v2", "v3"], "Usage:"), ([], "Invalid config")):
        with pytest.raises(SystemExit) as stopped:
            cli.main(arguments)
        printed = capsys.readouterr().out
        assert stopped.value.code == 1 and expected in printed
        assert "marker-of-a-value" not in printed


# --- The migration ----------------------------------------------------------------


async def test_the_migration_keeps_switches_and_covers_nothing_that_waits(
    db_engine: AsyncEngine, db_schema: None, committing_sessions: SessionFactory
) -> None:
    t = await two_tenants(committing_sessions)
    await switch_on(committing_sessions, REPO_A)

    async def scalar(statement: str) -> Any:
        async with committing_sessions() as session:
            return (await session.execute(text(statement))).scalar_one()

    await downgrade_test_database(db_engine, "0009")
    try:
        # A delivery the older release recorded, waiting during the upgrade.
        await t.world.execute(
            "INSERT INTO webhook_deliveries (delivery_id, event, action, "
            "github_installation_id, github_repository_id, payload_sha256, "
            "body_bytes, payload, status, received_at, next_attempt_at, expires_at) "
            "VALUES ('waiting-0001', 'pull_request', 'opened', 4242, 701, "
            "repeat('a', 64), 1, 'x', 'queued', now(), now(), now() + interval '1 day')"
        )
        gone = "SELECT count(*) FROM pg_tables WHERE tablename LIKE 'consent_text%'"
        assert await scalar(gone) == 0
    finally:
        await upgrade_test_database(db_engine)

    waiting = await delivery(committing_sessions, "waiting-0001")
    assert waiting.authorized_consent_id is None
    assert waiting.authorized_switch_on_number is None
    numbers = "SELECT reviews_switch_on_number FROM repositories WHERE id = "
    assert await scalar(numbers + str(t.repo_a)) == 1
    assert await scalar(numbers + str(t.repo_b)) == 0
    assert await scalar(
        f"SELECT reviews_enabled FROM repositories WHERE id = {t.repo_a}"  # noqa: S608
    )
    assert await _activated(committing_sessions) == [1]


async def test_the_way_down_is_closed_once_a_newer_text_is_in_force(
    db_engine: AsyncEngine, db_schema: None, committing_sessions: SessionFactory
) -> None:
    await put_text_into_force(committing_sessions, V2)

    with pytest.raises(DBAPIError, match="0010 has to stay"):
        await downgrade_test_database(db_engine, "0009")

    assert await _activated(committing_sessions) == [1, 2]


async def test_the_migration_ends_what_the_older_code_left_open(
    db_engine: AsyncEngine, db_schema: None, committing_sessions: SessionFactory
) -> None:
    """The older code applied an "added" and waited for the "removed"."""
    t = await two_tenants(committing_sessions)
    await _give(t, V1)
    await _enable(t, V1)
    async with committing_sessions() as session:
        given_at = (
            await session.execute(text("SELECT granted_at FROM repo_consents"))
        ).scalar_one()
    await downgrade_test_database(db_engine, "0009")
    try:
        await t.world.execute(
            "UPDATE repositories SET access_received_at = :at WHERE id = :id",
            at=given_at,
            id=t.repo_a,
        )
    finally:
        await upgrade_test_database(db_engine)

    assert await _consents(t) == [(V1, "repository_removed")]
    assert await _gate(t, V1) is ReviewGate.NO_CONSENT


def test_in_force_is_part_of_every_question() -> None:
    # Compiled, so it is what PostgreSQL gets, not what the source says.
    sql = str(consents.active_consents(V1))
    assert "max(consent_text_activations.version_number)" in sql
