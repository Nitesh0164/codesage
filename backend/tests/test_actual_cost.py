"""What a finished call did cost (``TokenUsage`` and ``actual_usd``)."""

import dataclasses
import decimal
from decimal import Decimal
from typing import Any

import pytest

from app.core.money import (
    MAX_PRICE_PER_MTOK,
    MAX_TOKENS,
    InvalidUsageError,
    TokenRates,
    TokenUsage,
    actual_usd,
    worst_case_usd,
)

D = Decimal
SMALLEST_USD = D("0.00000001")
# Four different prices, and writing to the cache is dearer than plain input.
RATES = TokenRates(
    input_usd=D(2), cached_input_usd=D(1), cache_write_usd=D(3), output_usd=D(8)
)
USAGE_FIELDS = [field.name for field in dataclasses.fields(TokenUsage)]


def _usage(plain: int, cached: int, written: int, output: int) -> TokenUsage:
    return TokenUsage(
        input_tokens=plain + cached + written,
        cached_input_tokens=cached,
        cache_write_tokens=written,
        output_tokens=output,
    )


# --- The tokens -------------------------------------------------------------------


@pytest.mark.parametrize("field", USAGE_FIELDS)
@pytest.mark.parametrize(
    "count", [-1, MAX_TOKENS + 1, True, False, 1.0, D(1), "1", None], ids=repr
)
def test_only_whole_numbers_in_range_are_tokens(field: str, count: Any) -> None:
    with pytest.raises(InvalidUsageError, match=f"^{field} "):
        dataclasses.replace(_usage(10, 0, 0, 10), **{field: count})


def test_a_call_without_input_is_no_usage() -> None:
    with pytest.raises(InvalidUsageError, match="without input"):
        _usage(0, 0, 0, 100)


@pytest.mark.parametrize(("cached", "written"), [(101, 0), (0, 101), (51, 50)])
def test_the_parts_cannot_be_more_than_the_whole(cached: int, written: int) -> None:
    with pytest.raises(InvalidUsageError, match="more than the whole"):
        TokenUsage(
            input_tokens=100,
            cached_input_tokens=cached,
            cache_write_tokens=written,
            output_tokens=1,
        )


def test_usage_at_the_bounds_is_accepted() -> None:
    # Nothing written, and all of the input from the cache.
    assert _usage(0, 1, 0, 0).input_tokens == 1
    assert _usage(0, 50, 50, 1).input_tokens == 100
    assert _usage(MAX_TOKENS, 0, 0, MAX_TOKENS).output_tokens == MAX_TOKENS


# --- The cost ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("usage", "cost"),
    [
        (_usage(1_000, 0, 0, 0), "0.002"),
        (_usage(0, 1_000, 0, 0), "0.001"),
        (_usage(0, 0, 1_000, 0), "0.003"),
        # 200 * 2 + 300 * 1 + 500 * 3 + 100 * 8 = 3,000 millionths.
        (_usage(200, 300, 500, 100), "0.003"),
        (_usage(200, 0, 0, 100), "0.0012"),
    ],
)
def test_each_kind_of_token_has_its_own_price(usage: TokenUsage, cost: str) -> None:
    assert actual_usd(RATES, usage) == D(cost)


def test_the_cost_is_rounded_up_once_and_at_the_end() -> None:
    least = D("0.000001")
    cheap = TokenRates(
        input_usd=least, cached_input_usd=least, cache_write_usd=least, output_usd=least
    )
    # Four parts of 1E-12 dollars: one smallest amount, not four, and not zero.
    assert actual_usd(cheap, _usage(1, 1, 1, 1)) == SMALLEST_USD
    # Exactly one smallest amount, then a single token more.
    assert actual_usd(cheap, _usage(9_997, 1, 1, 1)) == SMALLEST_USD
    assert actual_usd(cheap, _usage(9_998, 1, 1, 1)) == 2 * SMALLEST_USD


@pytest.mark.parametrize(
    ("cached", "written"), [(0, 0), (1_000, 0), (0, 1_000), (400, 300)]
)
def test_within_the_reserved_tokens_no_mixture_is_above_the_worst_case(
    cached: int, written: int
) -> None:
    usage = _usage(1_000 - cached - written, cached, written, 1_000)

    worst = worst_case_usd(RATES, input_tokens=1_000, output_tokens=1_000)
    assert actual_usd(RATES, usage) <= worst
    # And the dearest mixture reaches it.
    assert actual_usd(RATES, _usage(0, 0, 1_000, 1_000)) == worst


def test_the_largest_call_is_exact_in_any_decimal_context() -> None:
    top = MAX_PRICE_PER_MTOK - D("0.000001")
    rates = TokenRates(
        input_usd=top, cached_input_usd=top, cache_write_usd=top, output_usd=top
    )
    with decimal.localcontext() as context:
        context.prec = 3
        context.rounding = decimal.ROUND_DOWN
        assert actual_usd(rates, _usage(MAX_TOKENS, 0, 0, MAX_TOKENS)) == D(
            "199999.99998"
        )
