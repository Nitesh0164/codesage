"""The read-only delivery report: ``uv run poe deliveries``."""

import ast
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import ProgrammingError

from app.cli import deliveries as cli
from app.core.config import Settings
from app.services.webhook_deliveries import DeliveryReports
from support.connection_guard import expecting_refusals
from support.database import TEST_DB_SETTINGS
from support.deliveries import (
    LEAK_MARKER,
    T0,
    SessionFactory,
    all_deliveries,
    change,
    finish,
    record,
)

SettingsFactory = Callable[..., Settings]

SOURCE = Path(cli.__file__)


@pytest.fixture
def settings(make_settings: SettingsFactory) -> Settings:
    return make_settings(**TEST_DB_SETTINGS)


async def _some_deliveries(sessions: SessionFactory) -> None:
    await record(sessions, "waiting-0001", received_at=T0 + timedelta(minutes=3))
    await record(
        sessions,
        "done-0001",
        event="installation",
        action="created",
        received_at=T0 + timedelta(minutes=2),
    )
    await record(sessions, "dead-0001", received_at=T0 + timedelta(minutes=1))
    await finish(sessions, "done-0001", result="applied")
    await change(sessions, "dead-0001", "attempts = 5, error_type = 'ConnectionError'")
    await finish(sessions, "dead-0001", "dead", "attempts_exhausted")


async def test_report_shows_counts_and_the_newest_deliveries(
    settings: Settings, committing_sessions: SessionFactory
) -> None:
    await _some_deliveries(committing_sessions)
    lines: list[str] = []

    code = await cli.run(settings, out=lines.append)

    assert code == 0
    printed = "\n".join(lines)
    assert "  queued         1" in lines
    assert "  processed      1" in lines
    assert "  dead           1" in lines
    assert "  payloads held right now: 1" in lines
    assert "  waiting past the 24 hour limit: 1" in lines
    assert "  oldest waiting since (UTC): 2026-12-01 12:03:00" in lines
    assert "Newest 3:" in lines
    # Newest first, one line each.
    rows = lines[lines.index("Newest 3:") + 2 :]
    assert [row.split()[-1] for row in rows[:2]] == ["waiting-0001", "done-0001"]
    assert "processed  applied" in rows[1]
    assert "installation" in rows[1]
    assert rows[2].endswith("dead-0001  (last failure: ConnectionError)")
    assert "attempts_exhausted  5" in rows[2]
    # Ids and status words only.
    assert LEAK_MARKER not in printed


async def test_report_changes_nothing(
    settings: Settings, committing_sessions: SessionFactory
) -> None:
    await _some_deliveries(committing_sessions)
    before = await all_deliveries(committing_sessions)

    await cli.run(settings, out=lambda line: None)

    assert await all_deliveries(committing_sessions) == before


async def test_report_of_an_empty_table(
    settings: Settings, committing_sessions: SessionFactory
) -> None:
    lines: list[str] = []

    assert await cli.run(settings, out=lines.append) == 0

    assert "  queued         0" in lines
    assert "  oldest waiting since (UTC): -" in lines
    assert lines[-1] == "No deliveries recorded."


def test_report_code_can_only_read() -> None:
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }

    # Of the delivery code it uses the report and nothing that writes.
    assert "DeliveryReports" in imported
    assert not imported & {"DeliveryIntake", "WebhookProcessor", "SyntheticRecords"}
    source = SOURCE.read_text(encoding="utf-8")
    assert "row.payload" not in source
    assert "session.begin" not in source


async def test_unreachable_database_is_explained_without_driver_details(
    make_settings: SettingsFactory, db_engine: Any
) -> None:
    # Nothing listens on port 1. (`db_engine` only marks the test as `db`.)
    settings = make_settings(**(TEST_DB_SETTINGS | {"postgres_port": 1}))
    lines: list[str] = []

    with expecting_refusals(as_outage=True) as refusals:
        code = await cli.run(settings, out=lines.append)

    # Only the dead service was asked for, and nothing else.
    assert {(r.kind, r.part, r.found) for r in refusals} == {
        ("PostgreSQL", "port", "1")
    }
    printed = "\n".join(lines)
    assert code == 3
    assert "The report could not be read" in lines[0]
    assert "uv run poe db-upgrade" in printed
    assert TEST_DB_SETTINGS["postgres_password"] not in printed
    assert "127.0.0.1" not in printed


async def test_missing_table_is_explained_without_the_statement(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_table(self: DeliveryReports, latest: int = 15) -> Any:
        raise ProgrammingError(
            "SELECT secret_statement", {}, Exception("relation does not exist")
        )

    monkeypatch.setattr(DeliveryReports, "overview", no_table)
    lines: list[str] = []

    code = await cli.run(settings, out=lines.append)

    printed = "\n".join(lines)
    assert code == 3
    assert "(Exception)" in lines[0]
    assert "secret_statement" not in printed
    assert "relation does not exist" not in printed


def test_main_reports_invalid_settings_without_values(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("POSTGRES_PASSWORD", "short-recognisable-value")
    monkeypatch.setenv("REDIS_PASSWORD", "r" * 32)

    with pytest.raises(SystemExit) as caught:
        cli.main()

    printed = capsys.readouterr().out
    assert caught.value.code == 1
    assert "postgres_password" in printed
    assert "short-recognisable-value" not in printed


def test_main_exits_with_the_result_of_the_report(
    monkeypatch: pytest.MonkeyPatch, make_settings: SettingsFactory
) -> None:
    async def read(settings: Settings) -> int:
        return 0

    monkeypatch.setattr(cli, "get_settings", lambda: make_settings())
    monkeypatch.setattr(cli, "run", read)

    with pytest.raises(SystemExit) as caught:
        cli.main()

    assert caught.value.code == 0
