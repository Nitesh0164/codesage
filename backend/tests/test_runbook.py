"""``docs/runbook.md``: its SQL is run as it is written there, and every name in it has
to exist. A wrong word in there costs time at the worst moment."""

import re
import tomllib
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.models import Base
from support.accounts import SessionFactory
from support.budget import (
    book,
    insert_periods,
    insert_price,
    insert_reservation,
    set_state,
)

ROOT = Path(__file__).parents[2]
RUNBOOK = ROOT / "docs" / "runbook.md"
TEXT = RUNBOOK.read_text(encoding="utf-8")
# Two parts tell of a database of their own, and have tests of their own.
OWN_WORDS = TEXT.split("## The budget books are out of balance")[0]
INLINE = re.findall(r"`([^`\n]+)`", re.sub(r"```.*?```", "", TEXT, flags=re.S))


def _sources(folder: str, pattern: str) -> str:
    return "\n".join(
        one.read_text(encoding="utf-8") for one in (ROOT / folder).rglob(pattern)
    )


def _heading_link(title: str) -> str:
    return re.sub(r"[^a-z0-9 -]", "", title.lower()).replace(" ", "-")


def test_every_word_of_the_log_and_every_end_exists() -> None:
    code = _sources("backend/src/app", "*.py")
    columns = {c.name for t in Base.metadata.tables.values() for c in t.columns}
    # Or a column that a query of the runbook makes itself.
    known = columns | set(Base.metadata.tables) | set(re.findall(r"\bAS (\w+)", TEXT))
    words = {one for one in INLINE if re.fullmatch(r"[a-z]+(_[a-z]+)+", one)}
    # Names of the database that gets restored.
    words -= {"codesage_restored", "codesage_before_restore"}
    assert len(words) > 50
    missing = {one for one in words if f'"{one}"' not in code and one not in known}
    assert missing == set()


def test_every_setting_exists() -> None:
    names = set(re.findall(r"`([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)(?:=[^`]*)?`", TEXT))
    assert {"OPENAI_LIVE", "TOKEN_ENCRYPTION_KEYS", "POSTGRES_PASSWORD"} <= names
    assert {one for one in names if one.lower() not in Settings.model_fields} == set()


def test_every_command_exists() -> None:
    project = tomllib.loads(
        (ROOT / "backend" / "pyproject.toml").read_text(encoding="utf-8")
    )
    tasks = set(re.findall(r"uv run poe ([a-z-]+)", TEXT))
    assert {"deliveries", "model-price", "consent-text-activate"} <= tasks
    assert tasks <= set(project["tool"]["poe"]["tasks"])

    modules = set(re.findall(r"python -m (app[\w.]+)", TEXT))
    assert {"app.cli.deliveries", "app.cli.rotate_keys"} <= modules
    assert {one for one in modules if find_spec(one) is None} == set()

    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text("utf-8"))[
        "services"
    ]
    named: set[str] = set()
    for line in re.findall(
        r"docker compose --profile prod (?:stop|up|logs|exec)(.*)", OWN_WORDS
    ):
        # Up to the first thing that is no name: the end of a command, or python.
        plain = re.split(r"`| python ", line)[0]
        plain = re.sub(r"--(?:since|tail) \S+|--[a-z-]+", "", plain)
        named |= set(plain.split())
    assert {"review-worker", "egress-proxy", "api"} <= named <= set(services)

    units = set(re.findall(r"codesage-(?:sandbox-worker|firewall|backup)\b", TEXT))
    for unit in units:
        assert (ROOT / "infra" / f"{unit}.service").is_file(), unit


def test_every_option_of_the_price_command_exists() -> None:
    source = (ROOT / "backend/src/app/cli/model_prices.py").read_text(encoding="utf-8")
    for line in re.findall(r"model(?:_prices|-price) add (.*)", OWN_WORDS):
        options = re.findall(r"--[a-z-]+", line)
        assert len(options) == 5
        assert all(f'"{one}"' in source for one in options)


def test_every_button_page_and_link_exists() -> None:
    pages = _sources("frontend/src", "*.tsx")
    shown = re.findall(r"(?i:button|page)\s+\*\*([^*]+)\*\*", TEXT)
    assert {"Stop all AI calls", "Lift the stop", "Switches"} <= set(shown)
    for one in shown:
        assert re.search(rf"[\"'>]{re.escape(one)}[\"'<]", pages), one

    titles = {_heading_link(t) for t in re.findall(r"^#+ (.+)$", TEXT, re.M)}
    links = re.findall(r"\]\(#([^)]+)\)", TEXT)
    assert len(links) > 10
    assert set(links) <= titles
    for path in re.findall(r"`((?:docs|infra|backend)/[\w./-]+)`", TEXT):
        assert (ROOT / path).exists(), path


def _statements(name: str) -> list[str]:
    (block,) = re.findall(rf"<!-- test: {name} -->\s*```sql\n(.*?)```", TEXT, re.S)
    return [one for one in block.split(";") if one.strip()]


@pytest.mark.db
@pytest.mark.parametrize("still_wrong", [False, True])
async def test_the_books_are_repaired_or_the_proof_fails(
    session_factory: SessionFactory, still_wrong: bool
) -> None:
    (difference,) = _statements("difference")
    (triggers,) = _statements("triggers")
    switch_off, repair, check, switch_on = _statements("repair")
    async with session_factory() as session, session.begin():

        async def run(statement: str) -> Any:
            return await session.execute(text(statement))

        price, periods = await insert_price(session), await insert_periods(session)
        for state in ("settled", "dispatched"):
            one = await insert_reservation(session, price, periods)
            await set_state(session, one, "dispatched")
            if state == "settled":
                await set_state(session, one, state)
        await book(session, periods)
        await run("SET CONSTRAINTS ALL IMMEDIATE")
        assert (await run(difference)).all() == []
        right = (await run("SELECT * FROM budget_periods ORDER BY id")).all()

        # What only somebody with the triggers off can do: too much, and too little.
        await run("ALTER TABLE budget_periods DISABLE TRIGGER USER")
        await run("UPDATE budget_periods SET spent_usd = 0.5 WHERE period = 'day'")
        await run("UPDATE budget_periods SET reserved_usd = 0 WHERE scope = 'account'")
        await run("ALTER TABLE budget_periods ENABLE TRIGGER USER")
        await run("SET CONSTRAINTS ALL DEFERRED")
        assert len((await run(difference)).all()) == 2

        await run(switch_off)
        if still_wrong:
            await run("UPDATE budget_periods SET spent_usd = 0.4 WHERE period = 'day'")
            with pytest.raises(IntegrityError, match="do not match the reservations"):
                async with session.begin_nested():
                    await run(check)
            return
        await run(repair)
        await run(check)
        await run(switch_on)

        assert (await run("SELECT * FROM budget_periods ORDER BY id")).all() == right
        assert (await run(difference)).all() == []
        assert (await run(triggers)).all() == []
