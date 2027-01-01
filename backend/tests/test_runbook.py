"""The SQL of ``docs/runbook.md``, run as it is written there."""

import re
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from support.accounts import SessionFactory
from support.budget import (
    book,
    insert_periods,
    insert_price,
    insert_reservation,
    set_state,
)

pytestmark = pytest.mark.db

RUNBOOK = Path(__file__).parents[2] / "docs" / "runbook.md"


def _statements(name: str) -> list[str]:
    written = RUNBOOK.read_text(encoding="utf-8")
    (block,) = re.findall(rf"<!-- test: {name} -->\s*```sql\n(.*?)```", written, re.S)
    return [one for one in block.split(";") if one.strip()]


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
