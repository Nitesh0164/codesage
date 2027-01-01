"""Shows and enters what the model costs: ``uv run poe model-price``.

Without arguments: the configured model, its price in force, the ones that
are scheduled, and what one call can cost at most with the configured token
limits. Without a price no call can be made.

``add`` enters a price for the configured model, in US dollars per million
tokens, as read on OpenAI's page:

    uv run poe model-price add --input 0.10 --cached-input 0.01
        --cache-write 0.125 --output 0.50 --max-input-tokens 272000
        [--effective-from 2027-01-01T00:00:00Z] --yes

(all on one line; the numbers are an example, not a price). A price can
never be changed or removed, so without ``--yes`` it is only shown and
nothing is written. A mistake is corrected by adding another one.

Asks nobody but the database: the numbers come from the person who types.

Exit codes: 0 done, or only shown; 1 the arguments or the configuration are
invalid; 2 the price was refused, or there is none that covers a call; 3 the
database cannot be reached.
"""

import argparse
import asyncio
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import NoReturn

from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError

from app.core.clock import utc_now
from app.core.config import Settings, get_settings
from app.core.database import create_engine, create_session_factory
from app.core.money import (
    InvalidAmountError,
    InvalidPriceError,
    TokenRates,
    parse_usd,
    worst_case_usd,
)
from app.services.model_prices import (
    NewPrice,
    PriceBook,
    PriceList,
    PriceRefusedError,
)

Output = Callable[[str], None]


@dataclass(frozen=True)
class AddRequest:
    """What was typed after ``add``. The model comes from the settings."""

    rates: TokenRates
    max_input_tokens: int
    effective_from: datetime | None
    confirmed: bool


def _print(line: str) -> None:
    sys.stdout.write(line + "\n")


# --- Reading the arguments ----------------------------------------------------


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse would exit with 2, which means "refused" here.
        _print(f"Invalid arguments: {message}")
        _print("See: uv run poe model-price --help")
        raise SystemExit(1)


def _price(typed: str) -> Decimal:
    try:
        return parse_usd(typed)
    except InvalidAmountError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _tokens(typed: str) -> int:
    # int() alone would also take "1_000" and digits of other scripts.
    if not (typed.isascii() and typed.isdigit() and len(typed) <= 9):
        raise argparse.ArgumentTypeError("not a plain number of tokens")
    return int(typed)


def _moment(typed: str) -> datetime:
    try:
        moment = datetime.fromisoformat(typed)
        if moment.utcoffset() is None:
            # Whose midnight? Guessing could be wrong by half a day.
            raise argparse.ArgumentTypeError(
                "needs a UTC offset, such as 2027-01-01T00:00:00Z"
            )
        return moment.astimezone(UTC)
    except (ValueError, OverflowError):
        raise argparse.ArgumentTypeError(
            "not a time such as 2027-01-01T00:00:00Z"
        ) from None


def parse_arguments(arguments: Sequence[str]) -> AddRequest | None:
    """None: only show. Exits with 1 for anything that cannot be read."""
    # allow_abbrev=False: "--cache" must not pass for one of two prices.
    parser = _Parser(
        prog="model-price",
        description="Shows or adds the price of the configured model.",
        allow_abbrev=False,
    )
    commands = parser.add_subparsers(dest="command", metavar="add")
    add = commands.add_parser(
        "add", help="add a price (US dollars per million tokens)", allow_abbrev=False
    )
    for option, meaning in (
        ("--input", "input"),
        ("--cached-input", "input read from the cache"),
        ("--cache-write", "input written to the cache"),
        ("--output", "output, reasoning included"),
    ):
        add.add_argument(
            option, type=_price, required=True, metavar="USD", help=meaning
        )
    add.add_argument(
        "--max-input-tokens",
        type=_tokens,
        required=True,
        metavar="N",
        help="the most input per call the price holds for",
    )
    add.add_argument(
        "--effective-from",
        type=_moment,
        metavar="TIME",
        help="when it starts, with UTC offset (default: when it is saved)",
    )
    add.add_argument("--yes", action="store_true", help="really add it, for good")

    given = parser.parse_args(arguments)
    if given.command is None:
        return None
    try:
        rates = TokenRates(
            input_usd=given.input,
            cached_input_usd=given.cached_input,
            cache_write_usd=given.cache_write,
            output_usd=given.output,
        )
    except InvalidPriceError as exc:
        add.error(str(exc))
    return AddRequest(
        rates=rates,
        max_input_tokens=given.max_input_tokens,
        effective_from=given.effective_from,
        confirmed=given.yes,
    )


# --- Printing -----------------------------------------------------------------


def _time(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _show_rates(rates: TokenRates, max_input_tokens: int, out: Output) -> None:
    # ":f" because str() would write a small amount as 1E-6.
    out("  US dollars per million tokens:")
    out(f"    input        {rates.input_usd:f}")
    out(f"    cached input {rates.cached_input_usd:f}")
    out(f"    cache write  {rates.cache_write_usd:f}")
    out(f"    output       {rates.output_usd:f}")
    out(f"  for calls with at most {max_input_tokens} input tokens")


def _show_most(settings: Settings, rates: TokenRates, out: Output) -> bool:
    """What one call can cost at most. False: the settings make no sense."""
    input_tokens = settings.llm_max_input_tokens_per_call
    output_tokens = settings.llm_max_output_tokens_per_call
    try:
        cost = worst_case_usd(
            rates, input_tokens=input_tokens, output_tokens=output_tokens
        )
    except InvalidAmountError:
        out("Invalid configuration: LLM_MAX_OUTPUT_TOKENS_PER_CALL is too high.")
        return False
    out(
        f"one call costs at most {cost:f} US dollars "
        f"({input_tokens} tokens in, {output_tokens} out)"
    )
    return True


def _show_list(settings: Settings, prices: PriceList, out: Output) -> int:
    input_tokens = settings.llm_max_input_tokens_per_call
    price = prices.in_force
    out(f"model: {settings.llm_model}")
    if price is None:
        out("price in force: NONE. No call can be made.")
    else:
        out(f"price in force: version {price.id}, since {_time(price.effective_from)}")
        _show_rates(price.rates, price.max_input_tokens, out)
    for coming in prices.scheduled:
        out(f"scheduled: version {coming.id}, from {_time(coming.effective_from)}")
        _show_rates(coming.rates, coming.max_input_tokens, out)
    if price is None:
        return 2
    if price.max_input_tokens < input_tokens:
        out(
            f"The price does not cover LLM_MAX_INPUT_TOKENS_PER_CALL ({input_tokens}): "
            "longer calls cannot be made."
        )
        return 2
    return 0 if _show_most(settings, price.rates, out) else 1


# --- Running ------------------------------------------------------------------


async def run(
    settings: Settings, request: AddRequest | None, out: Output = _print
) -> int:
    new: NewPrice | None = None
    call_limit = settings.llm_max_input_tokens_per_call
    if request is not None:
        new = NewPrice(
            model=settings.llm_model,
            rates=request.rates,
            max_input_tokens=request.max_input_tokens,
            effective_from=request.effective_from,
        )
        out(f"model: {new.model}")
        _show_rates(new.rates, new.max_input_tokens, out)
        start = new.effective_from
        out(f"  from {'the moment it is saved' if start is None else _time(start)}")
        try:
            new.check(call_limit=call_limit, now=utc_now())
        except PriceRefusedError as exc:
            out(f"Refused: {exc}.")
            return 2
        # Nothing can check a price against OpenAI's page. A comma in the
        # wrong place is easiest to see in what a call would cost.
        if not _show_most(settings, new.rates, out):
            return 1
        if not request.confirmed:
            out("Nothing was added. A price is final: check it, then add --yes.")
            return 0

    engine = create_engine(settings)
    problem: str | None = None
    try:
        book = PriceBook(create_session_factory(engine), utc_now)
        if new is not None:
            added = await book.add(new, call_limit=call_limit)
            out(f"Added: version {added.id}, from {_time(added.effective_from)}.")
            return 0
        prices = await book.list(settings.llm_model)
    except PriceRefusedError as exc:
        out(f"Refused: {exc}.")
        return 2
    except DBAPIError as exc:
        # Only the type: a driver message may quote connection details.
        problem = type(exc.orig).__name__
    except OSError as exc:
        problem = type(exc).__name__
    finally:
        await engine.dispose()
    if problem is not None:
        out(f"The database could not be used ({problem}). It needs:")
        out("  uv run poe up           PostgreSQL")
        out("  uv run poe db-upgrade   the tables (once, and after each new migration)")
        return 3
    return _show_list(settings, prices, out)


def main(arguments: Sequence[str] | None = None) -> None:
    request = parse_arguments(sys.argv[1:] if arguments is None else arguments)
    try:
        settings = get_settings()
    except ValidationError as exc:
        _print("Invalid configuration:")
        for error in exc.errors(include_input=False, include_url=False):
            name = ".".join(str(part) for part in error["loc"]) or "settings"
            _print(f"  {name}: {error['msg']}")
        raise SystemExit(1) from None
    raise SystemExit(asyncio.run(run(settings, request)))


if __name__ == "__main__":
    main()
