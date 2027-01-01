"""The row of switches (``app_settings``) and how it is read."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AppSettings
from app.repositories.app_settings import (
    Switches,
    new_users_allowed,
    pull_emergency_stop,
    read_switches,
)
from app.repositories.context import SystemContext, UserContext

TEST = SystemContext("app_settings_tests")
# Has to be enough in an emergency. The database fills in the rest.
STOP = "UPDATE app_settings SET ai_emergency_stop = true"


@pytest.fixture
async def session(db_schema: None, db_session: AsyncSession) -> AsyncSession:
    return db_session


async def test_after_the_migration_ai_and_sandbox_are_off(
    session: AsyncSession,
) -> None:
    switches = await read_switches(session, TEST)

    assert switches == Switches(
        ai_enabled=False,
        sandbox_enabled=False,
        signups_enabled=True,
        ai_emergency_stop=False,
    )
    assert not switches.ai_allowed


@pytest.mark.parametrize(
    "column", ["ai_enabled", "sandbox_enabled", "signups_enabled", "ai_emergency_stop"]
)
async def test_every_switch_is_read_from_its_own_column(
    session: AsyncSession, column: str
) -> None:
    before = await read_switches(session, TEST)
    await session.execute(
        text(
            STOP
            if column == "ai_emergency_stop"
            else f"UPDATE app_settings SET {column} = NOT {column}"  # noqa: S608
        )
    )
    after = await read_switches(session, TEST)

    changed = [
        name for name in vars(before) if getattr(before, name) != getattr(after, name)
    ]
    assert changed == [column]


async def test_the_emergency_stop_beats_the_everyday_switch(
    session: AsyncSession,
) -> None:
    await session.execute(text("UPDATE app_settings SET ai_enabled = true"))
    assert (await read_switches(session, TEST)).ai_allowed

    await session.execute(text(STOP))

    switches = await read_switches(session, TEST)
    assert switches.ai_enabled and switches.ai_emergency_stop
    assert not switches.ai_allowed


async def test_a_change_is_seen_though_the_row_was_loaded_before(
    session: AsyncSession,
) -> None:
    loaded = await session.get_one(AppSettings, 1)
    await session.execute(text(STOP))

    assert loaded.ai_emergency_stop is False  # what the session remembers
    assert (await read_switches(session, TEST)).ai_emergency_stop is True


async def test_without_the_row_everything_is_off_and_stopped(
    session: AsyncSession,
) -> None:
    # Only TRUNCATE gets past the trigger; no code of the app does that.
    await session.execute(text("TRUNCATE app_settings"))

    switches = await read_switches(session, TEST)

    assert switches == Switches(
        ai_enabled=False,
        sandbox_enabled=False,
        signups_enabled=False,
        ai_emergency_stop=True,
    )
    assert not switches.ai_allowed


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("DELETE FROM app_settings", "has to stay"),
        ("INSERT INTO app_settings (id) VALUES (2)", "one_row"),
        ("INSERT INTO app_settings (id) VALUES (1)", "pk_app_settings"),
        ("UPDATE app_settings SET id = 2", "one_row"),
        # No trigger fills in what an INSERT leaves out, so the check does it.
        *(
            (
                f"INSERT INTO app_settings (id, {columns}) VALUES (1, {values})",  # noqa: S608
                "stop_has_time_and_reason",
            )
            for columns, values in (
                ("ai_emergency_stop", "true"),
                ("ai_emergency_stop, ai_emergency_stopped_at", "true, now()"),
                ("ai_emergency_stop, ai_emergency_stop_reason", "true, 'test'"),
                ("ai_emergency_stopped_at", "now()"),
                ("ai_emergency_stop_reason", "'test'"),
            )
        ),
    ],
)
async def test_the_database_keeps_one_consistent_row(
    session: AsyncSession, statement: str, message: str
) -> None:
    with pytest.raises(IntegrityError, match=message):
        await session.execute(text(statement))


async def _stop_state(session: AsyncSession) -> tuple[Any, ...]:
    """On or off, since when (as "is it now()?" and as a time), and why."""
    rows = await session.execute(
        text(
            "SELECT ai_emergency_stop, ai_emergency_stopped_at = now(), "
            "ai_emergency_stopped_at, ai_emergency_stop_reason FROM app_settings"
        )
    )
    return tuple(rows.one())


async def test_one_word_is_enough_to_stop_and_the_rest_is_filled_in(
    session: AsyncSession,
) -> None:
    await session.execute(text(STOP))

    on, since_now, _, reason = await _stop_state(session)
    assert (on, since_now, reason) == (True, True, "no reason given")


async def test_a_given_reason_and_the_time_of_the_stop_stay(
    session: AsyncSession,
) -> None:
    began = datetime(2026, 1, 1, tzinfo=UTC)
    await session.execute(
        text(
            STOP + ", ai_emergency_stopped_at = :at, ai_emergency_stop_reason = 'bill'"
        ),
        {"at": began},
    )
    # Another switch, and pressing the button a second time.
    for statement in ("UPDATE app_settings SET ai_enabled = true", STOP):
        await session.execute(text(statement))
        assert await _stop_state(session) == (True, False, began, "bill"), statement


async def test_ending_the_stop_clears_time_and_reason(session: AsyncSession) -> None:
    await session.execute(text(STOP + ", ai_emergency_stop_reason = 'bill'"))

    await session.execute(text("UPDATE app_settings SET ai_emergency_stop = false"))

    assert await _stop_state(session) == (False, None, None, None)


async def test_time_and_reason_without_a_stop_are_not_kept(
    session: AsyncSession,
) -> None:
    await session.execute(
        text(
            "UPDATE app_settings SET ai_emergency_stopped_at = now(), "
            "ai_emergency_stop_reason = 'test'"
        )
    )

    assert await _stop_state(session) == (False, None, None, None)


@pytest.mark.parametrize(
    "ctx", [None, "system", UserContext(1)], ids=["nothing", "text", "user"]
)
async def test_only_the_system_reads_the_switches(ctx: Any) -> None:
    session: Any = None
    with pytest.raises(TypeError, match="a SystemContext is required"):
        await read_switches(session, ctx)
    with pytest.raises(TypeError, match="a SystemContext is required"):
        await new_users_allowed(session, ctx)


# --- Pulling the stop ----------------------------------------------------------------


async def _stop(session: AsyncSession) -> tuple[bool, str, datetime]:
    row = await session.execute(
        text(
            "SELECT ai_emergency_stop, ai_emergency_stop_reason, "
            "ai_emergency_stopped_at FROM app_settings"
        )
    )
    on, reason, at = row.one()
    return on, reason, at


async def test_each_stop_is_a_new_one(session: AsyncSession) -> None:
    """An administrator lifts the stop that was shown, by its time. With the time of the
    first one the second would be lifted as well, and nobody would have seen it."""
    assert await pull_emergency_stop(session, TEST, "first") is True
    on, reason, first = await _stop(session)
    assert (on, reason) == (True, "first")

    assert await pull_emergency_stop(session, TEST, "second") is True
    on, reason, second = await _stop(session)
    assert (on, reason) == (True, "second")
    assert second > first


async def test_a_stop_is_later_than_the_one_before_also_by_a_wrong_clock(
    session: AsyncSession,
) -> None:
    await session.execute(
        text(
            "UPDATE app_settings SET ai_emergency_stop = true, "
            "ai_emergency_stopped_at = now() + interval '1 day'"
        )
    )
    _, _, before = await _stop(session)
    await pull_emergency_stop(session, TEST, "x")
    assert (await _stop(session))[2] == before + timedelta(microseconds=1)


@pytest.mark.parametrize("again", ["first", "another"])
async def test_what_is_tried_again_and_again_changes_no_stop(
    session: AsyncSession, again: str
) -> None:
    assert await pull_emergency_stop(session, TEST, "first", only_if_off=True) is True
    before = await _stop(session)
    assert await pull_emergency_stop(session, TEST, again, only_if_off=True) is False
    assert await _stop(session) == before


async def test_a_stop_does_not_fail_over_a_long_reason(session: AsyncSession) -> None:
    assert await pull_emergency_stop(session, TEST, "x" * 5000) is True

    reason = await session.scalar(
        text("SELECT ai_emergency_stop_reason FROM app_settings")
    )
    assert reason == "x" * 200
