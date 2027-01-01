"""Exact amounts of money, and what an AI call can cost at most.

Three rules:

1. **Never a float.** 0.1 + 0.2 is not 0.3 in floating point. Amounts are
   ``Decimal`` here and ``NUMERIC`` in PostgreSQL.
2. **Round against ourselves.** A cost is rounded up, a limit down, to
   ``USD_PLACES`` decimal places. So rounding can only make CodeSage stop
   too early, never spend too much.
3. **No silent rounding in the database.** PostgreSQL rounds a value with too
   many decimal places to the NEAREST one, without a word. Whatever is
   stored went through one of the functions below first.

A missing or impossible price is an error (``InvalidPriceError``), never a
cost of zero.
"""

from dataclasses import dataclass, fields
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    Context,
    Decimal,
    localcontext,
)

# NUMERIC(18, 8): up to 9,999,999,999.99999999 dollars. One token of the
# cheapest kind costs 0.00000001 dollars at $0.01 per million.
USD_DIGITS = 18
USD_PLACES = 8
# NUMERIC(12, 6), in dollars per million tokens.
PRICE_DIGITS = 12
PRICE_PLACES = 6
# Above this it is a typing mistake. Also what keeps NaN out in the database:
# PostgreSQL sorts NaN above every number, so "> 0" alone would let it in.
MAX_PRICE_PER_MTOK = Decimal(10_000)
MAX_USD = Decimal(1_000_000)
MAX_TOKENS = 10_000_000

_MILLION = Decimal(1_000_000)
# Enough digits for every product below, so only `quantize` ever rounds.
_EXACT = Context(prec=60)


class InvalidPriceError(ValueError):
    """There is no price that could be used. No call may be made."""


class InvalidAmountError(ValueError):
    """Not an amount of money that can be stored."""


def _places(places: int) -> Decimal:
    return Decimal(1).scaleb(-places)


def _is_decimal(value: object) -> bool:
    # `type(...) is`: no float, no int, no bool gets in unnoticed.
    return type(value) is Decimal and value.is_finite()


def _quantized(value: Decimal, places: int, rounding: str) -> Decimal:
    with localcontext(_EXACT):
        return value.quantize(_places(places), rounding=rounding)


def _usd(value: Decimal, rounding: str) -> Decimal:
    if not _is_decimal(value) or not 0 <= value <= MAX_USD:
        raise InvalidAmountError("not an amount between 0 and the maximum")
    return _quantized(value, USD_PLACES, rounding)


def cost_usd(value: Decimal) -> Decimal:
    """An amount that will be charged: rounded UP."""
    return _usd(value, ROUND_CEILING)


def limit_usd(value: Decimal) -> Decimal:
    """An amount that may be spent: rounded DOWN. Zero is no limit to work
    with, and refused."""
    limit = _usd(value, ROUND_FLOOR)
    if limit <= 0:
        raise InvalidAmountError("a limit has to be above zero")
    return limit


@dataclass(frozen=True)
class TokenRates:
    """Dollars per million tokens. Creating one checks it."""

    input_usd: Decimal
    cached_input_usd: Decimal
    # What OpenAI charges for writing input to its cache. Can be HIGHER than
    # the plain input price.
    cache_write_usd: Decimal
    output_usd: Decimal

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if not _is_decimal(value) or not 0 < value <= MAX_PRICE_PER_MTOK:
                raise InvalidPriceError(f"{field.name} is not a usable price")
            if _quantized(value, PRICE_PLACES, ROUND_CEILING) != value:
                raise InvalidPriceError(
                    f"{field.name} has more than {PRICE_PLACES} decimal places"
                )

    @property
    def highest_input_usd(self) -> Decimal:
        """Before the call nobody knows which part of the input comes from
        the cache or is written to it. So: the most expensive case."""
        return max(self.input_usd, self.cached_input_usd, self.cache_write_usd)


def worst_case_usd(
    rates: TokenRates, *, input_tokens: int, output_tokens: int
) -> Decimal:
    """What a call can cost at most, rounded up.

    ``input_tokens`` as measured, ``output_tokens`` as limited by
    ``max_output_tokens`` (reasoning tokens count toward it).
    """
    for count in (input_tokens, output_tokens):
        if type(count) is not int or not 0 < count <= MAX_TOKENS:
            raise InvalidAmountError("not a usable number of tokens")
    with localcontext(_EXACT):
        exact = (
            input_tokens * rates.highest_input_usd + output_tokens * rates.output_usd
        ) / _MILLION
    return cost_usd(exact)


class InvalidUsageError(ValueError):
    """What the provider reported cannot be true. The cost is unknown."""


@dataclass(frozen=True)
class TokenUsage:
    """What a finished call used, as the provider reported it. Creating one
    checks it: numbers that contradict each other are no usage at all.

    ``cached_input_tokens`` and ``cache_write_tokens`` are parts of
    ``input_tokens``. ``output_tokens`` includes reasoning.
    """

    input_tokens: int
    cached_input_tokens: int
    cache_write_tokens: int
    output_tokens: int

    def __post_init__(self) -> None:
        for field in fields(self):
            count = getattr(self, field.name)
            if type(count) is not int or not 0 <= count <= MAX_TOKENS:
                raise InvalidUsageError(f"{field.name} is not a number of tokens")
        if self.input_tokens == 0:
            raise InvalidUsageError("a call without input")
        if self.cached_input_tokens + self.cache_write_tokens > self.input_tokens:
            raise InvalidUsageError("the parts are more than the whole input")


def actual_usd(rates: TokenRates, usage: TokenUsage) -> Decimal:
    """What a finished call did cost, rounded up."""
    plain = usage.input_tokens - usage.cached_input_tokens - usage.cache_write_tokens
    with localcontext(_EXACT):
        exact = (
            plain * rates.input_usd
            + usage.cached_input_tokens * rates.cached_input_usd
            + usage.cache_write_tokens * rates.cache_write_usd
            + usage.output_tokens * rates.output_usd
        ) / _MILLION
    return cost_usd(exact)


def parse_usd(text: str) -> Decimal:
    """A number a person typed: ``0.10``, not ``1e-1``, ``NaN`` or ``0,10``."""
    cleaned = text.strip()
    if not cleaned.isascii() or not cleaned.replace(".", "", 1).isdigit():
        raise InvalidAmountError("not a plain number such as 0.10")
    return Decimal(cleaned)
