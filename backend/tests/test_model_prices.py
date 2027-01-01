"""What the model costs: the table, the price in force, and the command."""

import dataclasses
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.cli import model_prices as cli
from app.core.config import Settings
from app.core.money import MAX_TOKENS, TokenRates
from app.models import ModelPrice
from app.repositories.context import SystemContext, UserContext
from app.repositories.model_prices import add_price, price_in_force, prices_for
from app.services import model_prices as service
from app.services.model_prices import (
    NewPrice,
    PriceBook,
    PriceRefusedError,
    PriceUnavailableError,
    usable_price,
)
from support.budget import TEST_MODEL, insert_price
from support.connection_guard import expecting_refusals

SessionFactory = async_sessionmaker[AsyncSession]
MakeSettings = Callable[..., Settings]

TEST = SystemContext("model_price_tests")
D = Decimal
SECOND = timedelta(seconds=1)
TICK = timedelta(microseconds=1)
# Far enough away that no run of the tests reaches it.
LATER = datetime(2100, 1, 1, tzinfo=UTC)
# Four different numbers, so a mix-up of two columns shows.
RATES = TokenRates(
    input_usd=D("0.2"),
    cached_input_usd=D("0.02"),
    cache_write_usd=D("0.25"),
    output_usd=D("1.5"),
)
NEW = NewPrice(model=TEST_MODEL, rates=RATES, max_input_tokens=50_000)


@pytest.fixture
async def session(db_schema: None, db_session: AsyncSession) -> AsyncSession:
    return db_session


async def _count(factory: SessionFactory) -> int:
    async with factory() as session:
        found = await session.execute(text("SELECT count(*) FROM model_prices"))
        return int(found.scalar_one())


async def _id_in_force(
    session: AsyncSession, now: datetime, model: str = TEST_MODEL
) -> int | None:
    price = await price_in_force(session, TEST, model, now=now)
    return None if price is None else price.id


# --- Which price is in force ------------------------------------------------------


async def test_no_migration_brings_a_price(session: AsyncSession) -> None:
    found = await session.execute(text("SELECT count(*) FROM model_prices"))
    assert found.scalar_one() == 0


async def test_without_a_row_there_is_no_price(session: AsyncSession) -> None:
    assert await _id_in_force(session, LATER) is None
    assert await prices_for(session, TEST, TEST_MODEL) == []
    with pytest.raises(PriceUnavailableError, match="no price in force"):
        await usable_price(session, TEST_MODEL, now=LATER)


async def test_a_price_counts_from_its_very_moment_on(session: AsyncSession) -> None:
    first = await insert_price(session, effective_from=LATER)
    second = await insert_price(session, effective_from=LATER + SECOND)

    assert await _id_in_force(session, LATER - TICK) is None
    assert await _id_in_force(session, LATER) == first
    assert await _id_in_force(session, LATER + SECOND - TICK) == first
    assert await _id_in_force(session, LATER + SECOND) == second


async def test_the_start_decides_and_not_the_order_of_entry(
    session: AsyncSession,
) -> None:
    late = await insert_price(session, effective_from=LATER + SECOND)
    early = await insert_price(session, effective_from=LATER)

    assert await _id_in_force(session, LATER + SECOND) == late
    listed = await prices_for(session, TEST, TEST_MODEL)
    assert [price.id for price in listed] == [late, early]


async def test_of_two_with_the_same_time_the_last_entered_counts(
    session: AsyncSession,
) -> None:
    wrong = await insert_price(session, effective_from=LATER)
    corrected = await insert_price(session, effective_from=LATER)

    assert await _id_in_force(session, LATER) == corrected
    listed = await prices_for(session, TEST, TEST_MODEL)
    assert [price.id for price in listed] == [corrected, wrong]


async def test_a_price_is_for_exactly_one_model(session: AsyncSession) -> None:
    await insert_price(session, model=TEST_MODEL + "-pro", effective_from=LATER)

    for other in (TEST_MODEL, TEST_MODEL + "-pr", TEST_MODEL.upper() + "-PRO", ""):
        assert await _id_in_force(session, LATER, other) is None, other
        assert await prices_for(session, TEST, other) == [], other


async def test_a_usable_price_is_the_one_in_force(session: AsyncSession) -> None:
    expected = await insert_price(session, effective_from=LATER)

    price = await usable_price(session, TEST_MODEL, now=LATER)

    assert price.id == expected
    assert price.rates == TokenRates(
        input_usd=D(2), cached_input_usd=D(1), cache_write_usd=D(3), output_usd=D(8)
    )


@pytest.mark.parametrize("bad", ["NaN", "0", "-1", "10001"])
async def test_a_row_that_cannot_be_used_is_no_price(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    """The database refuses such a row. This is what happens if it did not."""

    async def damaged(*_: Any, **__: Any) -> ModelPrice:
        return ModelPrice(
            input_usd_per_mtok=D(1),
            cached_input_usd_per_mtok=D(1),
            cache_write_usd_per_mtok=D(1),
            output_usd_per_mtok=D(bad),
        )

    monkeypatch.setattr(service, "price_in_force", damaged)
    session: Any = None
    with pytest.raises(PriceUnavailableError, match="not usable") as refused:
        await usable_price(session, TEST_MODEL, now=LATER)
    assert refused.value.__cause__ is None and refused.value.__suppress_context__


# --- Adding -----------------------------------------------------------------------


async def test_added_prices_are_stored_exactly_and_start_now(
    session: AsyncSession,
) -> None:
    price = await add_price(
        session, TEST, model=TEST_MODEL, rates=RATES, max_input_tokens=50_000
    )

    stored = await session.execute(
        text("SELECT *, now() AS db_now FROM model_prices WHERE id = :id"),
        {"id": price.id},
    )
    row = stored.one()._mapping
    assert row["model"] == TEST_MODEL
    assert row["input_usd_per_mtok"] == D("0.2")
    assert row["cached_input_usd_per_mtok"] == D("0.02")
    assert row["cache_write_usd_per_mtok"] == D("0.25")
    assert row["output_usd_per_mtok"] == D("1.5")
    assert row["max_input_tokens"] == 50_000
    assert row["effective_from"] == row["db_now"] == price.effective_from
    assert price.rates == RATES


async def test_adding_does_not_commit(session: AsyncSession) -> None:
    await add_price(session, TEST, model=TEST_MODEL, rates=RATES, max_input_tokens=1)
    await session.rollback()

    assert await prices_for(session, TEST, TEST_MODEL) == []


@pytest.mark.parametrize(
    "ctx", [None, "system", UserContext(1)], ids=["nothing", "text", "user"]
)
async def test_only_the_system_reads_and_writes_prices(ctx: Any) -> None:
    session: Any = None
    for call in (
        price_in_force(session, ctx, TEST_MODEL, now=LATER),
        prices_for(session, ctx, TEST_MODEL),
        add_price(session, ctx, model=TEST_MODEL, rates=RATES, max_input_tokens=50_000),
    ):
        with pytest.raises(TypeError, match="a SystemContext is required"):
            await call


async def test_a_time_without_a_zone_is_refused() -> None:
    session: Any = None
    naive = LATER.replace(tzinfo=None)
    with pytest.raises(ValueError, match="time zone"):
        await price_in_force(session, TEST, TEST_MODEL, now=naive)
    with pytest.raises(ValueError, match="time zone"):
        await add_price(
            session,
            TEST,
            model=TEST_MODEL,
            rates=RATES,
            max_input_tokens=1,
            effective_from=naive,
        )


# --- The database's own rules -----------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE model_prices SET output_usd_per_mtok = 1",
        "UPDATE model_prices SET effective_from = effective_from + interval '1 day'",
        "UPDATE model_prices SET max_input_tokens = max_input_tokens",
        "DELETE FROM model_prices",
    ],
)
async def test_a_price_is_never_changed_or_deleted(
    session: AsyncSession, statement: str
) -> None:
    await insert_price(session)

    with pytest.raises(IntegrityError, match="append-only"):
        await session.execute(text(statement))


async def test_the_database_refuses_a_price_that_starts_in_the_past(
    session: AsyncSession,
) -> None:
    now = (await session.execute(text("SELECT now()"))).scalar_one()
    await insert_price(session, effective_from=now)

    with pytest.raises(IntegrityError, match="cannot start in the past"):
        await insert_price(session, effective_from=now - TICK)


@pytest.mark.parametrize("column", ["input", "cached", "cache_write", "output"])
@pytest.mark.parametrize("value", ["NaN", "0", "-0.000001", "10000.000001"])
async def test_the_database_refuses_an_unusable_price(
    session: AsyncSession, column: str, value: str
) -> None:
    with pytest.raises(IntegrityError, match="prices_usable"):
        await insert_price(session, **{column: D(value)})


async def test_the_database_takes_the_highest_and_the_lowest_price(
    session: AsyncSession,
) -> None:
    await insert_price(session, input=D("0.000001"), output=D(10_000))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"max_input": 0}, "max_input_tokens_range"),
        ({"max_input": MAX_TOKENS + 1}, "max_input_tokens_range"),
        ({"model": ""}, "model_is_a_name"),
        ({"model": "Test-Model"}, "model_is_a_name"),
        ({"model": "test model"}, "model_is_a_name"),
        ({"model": "test-model\n"}, "model_is_a_name"),
    ],
)
async def test_the_database_refuses_other_nonsense(
    session: AsyncSession, changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(IntegrityError, match=message):
        await insert_price(session, **changes)


# --- The price book ---------------------------------------------------------------


async def test_the_book_lists_what_counts_now_and_later(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session, session.begin():
        await insert_price(session, effective_from=LATER - SECOND)
        current = await insert_price(session, effective_from=LATER)
        last = await insert_price(session, effective_from=LATER + 2 * SECOND)
        await insert_price(session, effective_from=LATER + SECOND)
        corrected = await insert_price(session, effective_from=LATER + SECOND)
        await insert_price(session, model="other", effective_from=LATER + SECOND)
    book = PriceBook(session_factory, lambda: LATER)

    prices = await book.list(TEST_MODEL)

    assert prices.in_force is not None
    assert prices.in_force.id == current
    # The next one first, and without the mistake that was corrected.
    assert [price.id for price in prices.scheduled] == [corrected, last]


async def test_the_book_adds_for_good(
    committing_sessions: SessionFactory,
) -> None:
    book = PriceBook(committing_sessions)

    added = await book.add(
        dataclasses.replace(NEW, effective_from=LATER), call_limit=50_000
    )

    async with committing_sessions() as session:
        price = await usable_price(session, TEST_MODEL, now=LATER)
    assert (price.id, price.rates, price.max_input_tokens) == (added.id, RATES, 50_000)
    assert price.effective_from == LATER


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"max_input_tokens": 49_999}, "has to cover 50000 input tokens"),
        ({"max_input_tokens": MAX_TOKENS + 1}, "more than 10000000"),
        ({"effective_from": LATER - TICK}, "start in the past"),
        ({"model": "Test-Model"}, "not a name"),
        ({"model": "m" * 65}, "not a name"),
        ({"model": "test-model\n"}, "not a name"),
    ],
)
async def test_the_book_refuses_before_it_asks_the_database(
    changes: dict[str, Any], message: str
) -> None:
    unused: Any = None
    book = PriceBook(unused, lambda: LATER)

    with pytest.raises(PriceRefusedError, match=message):
        await book.add(dataclasses.replace(NEW, **changes), call_limit=50_000)


def test_the_limits_of_a_new_price_themselves_are_fine() -> None:
    for changes in (
        {"effective_from": LATER},
        {"model": "m" * 64},
        {"max_input_tokens": MAX_TOKENS},
    ):
        dataclasses.replace(NEW, **changes).check(call_limit=50_000, now=LATER)


async def test_a_clock_that_is_behind_does_not_get_a_price_into_the_past(
    session_factory: SessionFactory,
) -> None:
    past = datetime(2020, 1, 1, tzinfo=UTC)
    book = PriceBook(session_factory, lambda: past)

    with pytest.raises(PriceRefusedError, match="the database refused it"):
        await book.add(dataclasses.replace(NEW, effective_from=past), call_limit=1)

    assert await _count(session_factory) == 0


# --- The command: arguments -------------------------------------------------------

GIVEN = {
    "--input": "0.2",
    "--cached-input": "0.02",
    "--cache-write": "0.25",
    "--output": "1.5",
    "--max-input-tokens": "50000",
}


def _add(*flags: str, **changes: str | None) -> list[str]:
    """``add`` with every option; ``cached_input=None`` leaves one out."""
    options: dict[str, str | None] = {
        **GIVEN,
        **{"--" + name.replace("_", "-"): value for name, value in changes.items()},
    }
    pairs = [(k, v) for k, v in options.items() if v is not None]
    return ["add", *(part for pair in pairs for part in pair), *flags]


def _request(*flags: str, **changes: str | None) -> cli.AddRequest:
    request = cli.parse_arguments(_add(*flags, **changes))
    assert request is not None
    return request


def test_the_arguments_are_read_exactly() -> None:
    assert cli.parse_arguments([]) is None
    assert _request() == cli.AddRequest(
        rates=RATES, max_input_tokens=50_000, effective_from=None, confirmed=False
    )
    assert _request("--yes").confirmed


@pytest.mark.parametrize("typed", ["2100-01-01T00:00:00Z", "2100-01-01T05:30:00+05:30"])
def test_a_start_is_read_with_its_offset(typed: str) -> None:
    start = _request(effective_from=typed).effective_from
    assert start == LATER
    assert start is not None and start.tzinfo is UTC


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["remove"], "remove"),
        (["add"], "required"),
        *(
            (_add(**{name: None}), "required")
            for name in (
                "input",
                "cached_input",
                "cache_write",
                "output",
                "max_input_tokens",
            )
        ),
        # An abbreviation could mean either of two prices.
        (_add(cached_input=None) + ["--cached", "0.02"], "required"),
        (_add(input="1e-1"), "not a plain number"),
        (_add(input="NaN"), "not a plain number"),
        (_add(input="-1"), "not a plain number"),
        (_add(input="0"), "input_usd is not a usable price"),
        (_add(output="10001"), "output_usd is not a usable price"),
        (_add(cache_write="0.1234567"), "cache_write_usd has more than 6"),
        (_add(max_input_tokens="1_000_000"), "number of tokens"),
        (_add(max_input_tokens="-5"), "number of tokens"),
        (_add(max_input_tokens="\u0665"), "number of tokens"),
        (_add(max_input_tokens="9" * 5000), "number of tokens"),
        (_add(effective_from="2100-01-01"), "UTC offset"),
        (_add(effective_from="2100-01-01T00:00:00"), "UTC offset"),
        (_add(effective_from="tomorrow"), "not a time"),
        (_add(effective_from="9999-12-31T23:59:59-05:00"), "not a time"),
        (_add("--model", "other"), "--model"),
    ],
)
def test_what_cannot_be_read_exits_with_1(
    capsys: pytest.CaptureFixture[str], arguments: list[str], message: str
) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(arguments)

    printed = capsys.readouterr().out
    assert stopped.value.code == 1
    assert "Invalid arguments" in printed and message in printed


def test_an_invalid_configuration_exits_with_1_and_shows_no_value(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cli, "get_settings", lambda: Settings(app_env="marker-of-a-value")
    )
    with pytest.raises(SystemExit) as stopped:
        cli.main([])

    printed = capsys.readouterr().out
    assert stopped.value.code == 1 and "Invalid configuration" in printed
    assert "marker-of-a-value" not in printed


def test_main_hands_over_the_request_and_the_exit_code(
    monkeypatch: pytest.MonkeyPatch, make_settings: MakeSettings
) -> None:
    seen: list[cli.AddRequest | None] = []

    async def fake_run(settings: Settings, request: cli.AddRequest | None) -> int:
        seen.append(request)
        return 2

    monkeypatch.setattr(cli, "get_settings", make_settings)
    monkeypatch.setattr(cli, "run", fake_run)
    for arguments in ([], _add("--yes")):
        with pytest.raises(SystemExit) as stopped:
            cli.main(arguments)
        assert stopped.value.code == 2
    assert seen == [None, _request("--yes")]


# --- The command: what it does ----------------------------------------------------

Run = Callable[..., Any]


@pytest.fixture
def run(make_settings: MakeSettings) -> Run:
    async def _run(
        request: cli.AddRequest | None = None, **settings: Any
    ) -> tuple[int, str]:
        lines: list[str] = []
        chosen = make_settings(
            **{
                "llm_model": TEST_MODEL,
                "llm_max_input_tokens_per_call": 10_000,
                "llm_max_output_tokens_per_call": 2_000,
                **settings,
            }
        )
        code = await cli.run(chosen, request, lines.append)
        printed = "\n".join(lines)
        assert chosen.postgres_password.get_secret_value() not in printed
        return code, printed

    return _run


async def test_the_command_says_when_there_is_no_price(
    run: Run, committing_sessions: SessionFactory
) -> None:
    code, shown = await run()
    assert code == 2
    assert f"model: {TEST_MODEL}" in shown and "NONE. No call can be made." in shown

    # A price of another model or of the future changes nothing about that.
    async with committing_sessions() as session, session.begin():
        await insert_price(session, model="other")
        coming = await insert_price(session, effective_from=LATER)
    code, shown = await run()
    assert code == 2 and "NONE. No call can be made." in shown
    assert f"scheduled: version {coming}, from 2100-01-01 00:00:00 UTC" in shown


async def test_the_command_shows_the_price_and_the_worst_case(
    run: Run,
    committing_sessions: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with committing_sessions() as session, session.begin():
        version = await insert_price(
            session, effective_from=LATER, cached=D("0.000001")
        )
    monkeypatch.setattr(cli, "utc_now", lambda: LATER)

    code, shown = await run()

    assert code == 0
    assert f"in force: version {version}, since 2100-01-01 00:00:00 UTC" in shown
    # (10,000 * 3 + 2,000 * 8) / 1,000,000: with the highest input price.
    assert "at most 0.04600000 US dollars (10000 tokens in, 2000 out)" in shown
    # Never as 1E-6.
    assert "0.000001" in shown and "E-" not in shown

    # The same price, but calls longer than it was entered for.
    code, shown = await run(
        llm_max_input_tokens_per_call=100_001, llm_max_input_tokens_per_run=100_001
    )
    assert code == 2 and "does not cover" in shown and "costs at most" not in shown

    code, shown = await run(
        llm_max_output_tokens_per_call=MAX_TOKENS + 1,
        llm_max_output_tokens_per_run=MAX_TOKENS + 1,
    )
    assert code == 1 and "LLM_MAX_OUTPUT_TOKENS_PER_CALL" in shown


async def test_without_yes_nothing_is_written_nor_even_asked(
    run: Run, committing_sessions: SessionFactory
) -> None:
    # Port 1: had it opened a connection, this would have failed.
    code, shown = await run(_request(), postgres_port=1)

    assert code == 0
    assert "Nothing was added" in shown and "--yes" in shown
    # The one hint at a price that was typed ten times too low.
    assert "one call costs at most" in shown
    for part in (TEST_MODEL, "0.2", "0.02", "0.25", "1.5", "50000", "it is saved"):
        assert part in shown
    assert (await run(_request()))[0] == 0
    assert await _count(committing_sessions) == 0


async def test_with_yes_the_price_is_added_for_the_configured_model(
    run: Run, committing_sessions: SessionFactory
) -> None:
    code, shown = await run(
        _request("--yes", effective_from="2100-01-01T00:00:00Z"), llm_model="model-x"
    )

    assert code == 0 and "Added: version" in shown and "2100-01-01" in shown
    async with committing_sessions() as session:
        (price,) = await prices_for(session, TEST, "model-x")
    assert (price.rates, price.max_input_tokens) == (RATES, 50_000)
    assert price.effective_from == LATER

    code, shown = await run(_request("--yes"), llm_model="model-x")
    assert code == 0 and await _count(committing_sessions) == 2


@pytest.mark.parametrize("flags", [(), ("--yes",)], ids=["shown", "confirmed"])
@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"max_input_tokens": "9999"}, "has to cover 10000 input tokens"),
        ({"effective_from": "2020-01-01T00:00:00Z"}, "start in the past"),
    ],
)
async def test_a_refused_price_exits_with_2(
    run: Run, flags: tuple[str, ...], changes: dict[str, str], message: str
) -> None:
    code, shown = await run(_request(*flags, **changes), postgres_port=1)
    assert code == 2 and "Refused:" in shown and message in shown


async def test_a_refusal_by_the_database_exits_with_2(
    run: Run,
    committing_sessions: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Our clock is years behind; the database's is not.
    monkeypatch.setattr(cli, "utc_now", lambda: datetime(2019, 1, 1, tzinfo=UTC))

    code, shown = await run(_request("--yes", effective_from="2020-01-01T00:00:00Z"))

    assert code == 2 and "Refused: the database refused it" in shown
    assert await _count(committing_sessions) == 0


@pytest.mark.parametrize("adding", [False, True])
async def test_without_a_database_it_exits_with_3(run: Run, adding: bool) -> None:
    with expecting_refusals(as_outage=True):
        code, shown = await run(_request("--yes") if adding else None, postgres_port=1)

    assert code == 3 and "could not be used" in shown
    assert "127.0.0.1" not in shown and "postgresql" not in shown


@pytest.mark.parametrize("adding", [False, True])
async def test_what_the_driver_says_is_not_printed(
    run: Run, db_engine: AsyncEngine, adding: bool
) -> None:
    # DUMMY, TEST-ONLY VALUE. PostgreSQL answers with the name of the user.
    # pragma: allowlist nextline secret
    wrong = "dummy-wrong-test-only-password-000001"
    code, shown = await run(
        _request("--yes") if adding else None, postgres_password=wrong
    )

    assert code == 3
    # The kind of error, and nothing of its text.
    assert "could not be used (OperationalError)" in shown
    for detail in ("codesage_test", "authentication", "127.0.0.1", wrong):
        assert detail not in shown
