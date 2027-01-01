"""``infra/after-restore.sql``, run as it is, against the real triggers."""

import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.llm.types import LlmAnswer, LlmRefusal
from support.accounts import SessionFactory
from support.llm import LlmWorld, ScriptedProvider, llm_world

SCRIPT = (Path(__file__).parents[2] / "infra" / "after-restore.sql").read_text("utf-8")
Run = Callable[[], Awaitable[None]]


def test_it_is_one_transaction_and_no_trigger_is_touched() -> None:
    code = re.sub(r"--.*", "", SCRIPT)
    assert code.strip().startswith("BEGIN;") and code.strip().endswith("COMMIT;")
    assert len(re.findall(r"^(?:BEGIN|COMMIT);", code, re.MULTILINE)) == 2
    for word in ("TRIGGER", "session_replication_role", "ALTER", "TRUNCATE"):
        assert word.lower() not in code.lower(), word
    # What is deleted is a copy of what GitHub says, and no record.
    assert re.findall(r"DELETE FROM (\w+)", code) == ["user_credentials", "repo_access"]


@pytest.fixture
def run(db_engine: AsyncEngine) -> Run:
    async def _run() -> None:
        async with db_engine.connect() as connection:
            raw = (await connection.get_raw_connection()).driver_connection
            assert raw is not None
            try:
                # As psql sends it: many statements, with their own BEGIN and COMMIT.
                await raw.execute(SCRIPT)
            finally:
                if raw.is_in_transaction():
                    await raw.execute("ROLLBACK")

    return _run


@pytest.fixture
async def world(committing_sessions: SessionFactory, make_settings: Any) -> LlmWorld:
    """As in a backup: a consent, an approval, a session, and money that was spent."""
    world = await llm_world(committing_sessions, make_settings)
    await world.execute("UPDATE app_settings SET sandbox_enabled = true")
    await world.execute("UPDATE repositories SET sandbox_approved = true")
    await world.execute(
        "INSERT INTO sessions (user_id, token_sha256, created_at, last_seen_at, "
        "expires_at) SELECT id, decode(repeat('ab', 32), 'hex'), now(), now(), "
        "now() + interval '1 day' FROM users ORDER BY id LIMIT 1"
    )
    return world


async def _state(world: LlmWorld) -> dict[str, list[Any]]:
    queries = {
        "switches": "SELECT ai_enabled, sandbox_enabled, signups_enabled, "
        "ai_emergency_stop, "
        "ai_emergency_stop_reason FROM app_settings",
        "sessions": "SELECT id FROM sessions WHERE revoked_at IS NULL",
        "credentials": "SELECT user_id FROM user_credentials",
        "access": "SELECT user_id FROM repo_access",
        "synced": "SELECT id FROM users WHERE access_synced_at IS NOT NULL",
        "consents": "SELECT id FROM repo_consents WHERE revoked_at IS NULL",
        "repositories": "SELECT id FROM repositories "
        "WHERE reviews_enabled OR sandbox_approved",
        "room": "SELECT period, limit_usd - spent_usd - reserved_usd "
        "FROM budget_periods WHERE scope = 'global' ORDER BY period",
    }
    return {
        name: [tuple(row) for row in await world.rows(query)]
        for name, query in queries.items()
    }


CLOSED = {
    "switches": [
        (False, False, False, True, "a backup was restored, see docs/runbook.md")
    ],
    "sessions": [],
    "credentials": [],
    "access": [],
    "synced": [],
    "consents": [],
    "repositories": [],
}


@pytest.mark.db
async def test_everything_is_closed_also_the_second_time(
    world: LlmWorld, run: Run
) -> None:
    provider = ScriptedProvider()
    assert isinstance(await world.client(provider).ask(world.request()), LlmAnswer)
    spent = await world.money()
    assert spent[1] > 0
    before = await _state(world)
    assert all(before[name] for name in CLOSED)
    assert before["switches"][0][:4] == (True, True, True, False)
    people = await world.rows("SELECT id, github_user_id FROM users ORDER BY id")

    await run()
    first = await _state(world)
    assert first == {**CLOSED, "room": [("day", 0), ("month", 0)]}
    rows = await world.rows("SELECT * FROM repo_consents ORDER BY id")
    await run()
    assert await _state(world) == first
    # What is over is over: the second time changes no record.
    assert await world.rows("SELECT * FROM repo_consents ORDER BY id") == rows
    assert await world.money() == spent
    # People themselves stay: who was here before may sign in again.
    now = await world.rows("SELECT id, github_user_id FROM users ORDER BY id")
    assert now == people
    off = "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgenabled <> 'O'"
    assert await world.rows(off) == []


@pytest.mark.db
async def test_nothing_is_spent_this_month_even_if_all_is_opened_again(
    world: LlmWorld, run: Run
) -> None:
    provider = ScriptedProvider()
    client = world.client(provider)
    assert isinstance(await client.ask(world.request()), LlmAnswer)
    await run()

    # The clock of the test follows: what is asked now is younger than the restore.
    clock = world.t.world.clock
    clock.advance(seconds=(datetime.now(UTC) - clock.now).total_seconds() + 1)
    alice = await world.t.world.user(world.t.alice.github_user_id, world.t.alice.login)
    await world.t.world.sync(alice, i4242={701: "admin", 702: "admin"})
    consent = world.t.world.consent()
    await consent.give(alice, world.repository_id, accepted_version="v1")
    await consent.enable_reviews(alice, world.repository_id)
    assert len((await _state(world))["consents"]) == 1
    clock.advance(seconds=1)
    world.run_id = await world.add_run("after-the-restore")

    # Stop and switch are the first wall, the budget is the second.
    await client.ask(world.request())
    await world.execute(
        "UPDATE app_settings SET ai_emergency_stop = false, ai_enabled = true"
    )
    assert await client.ask(world.request()) is LlmRefusal.BUDGET
    assert len(provider.requests) == 1


@pytest.mark.db
async def test_a_month_that_the_backup_does_not_know_is_closed_too(
    world: LlmWorld, run: Run
) -> None:
    assert await world.rows("SELECT id FROM budget_periods") == []
    await run()
    await run()
    smallest = Decimal("0.00000001")
    assert (await _state(world))["room"] == [("day", smallest), ("month", smallest)]


@pytest.mark.db
async def test_if_something_stays_open_nothing_is_changed(
    world: LlmWorld, run: Run
) -> None:
    await world.execute("TRUNCATE app_settings")
    before = await _state(world)
    with pytest.raises(asyncpg.RaiseError, match="nothing was changed"):
        await run()
    assert await _state(world) == before
    await world.execute("INSERT INTO app_settings (id) SELECT 1")
