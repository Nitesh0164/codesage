"""Exact money (``app.core.money``): no float, no rounding in our favour."""

import dataclasses
import decimal
from decimal import Decimal
from typing import Any

import pytest

from app.core.money import (
    MAX_PRICE_PER_MTOK,
    MAX_TOKENS,
    MAX_USD,
    InvalidAmountError,
    InvalidPriceError,
    TokenRates,
    cost_usd,
    limit_usd,
    parse_usd,
    worst_case_usd,
)

D = Decimal
SMALLEST_USD = D("0.00000001")
SMALLEST_PRICE = D("0.000001")
RATES = TokenRates(
    input_usd=D(2), cached_input_usd=D(1), cache_write_usd=D(3), output_usd=D(8)
)
RATE_FIELDS = [field.name for field in dataclasses.fields(TokenRates)]

# What must never pass for an amount or a price.
NOT_EXACT: list[Any] = [
    0.5,
    1,
    True,
    "1",
    None,
    D("NaN"),
    D("sNaN"),
    D("Infinity"),
    D("-Infinity"),
]


# --- Amounts ----------------------------------------------------------------------


@pytest.mark.parametrize("value", NOT_EXACT, ids=repr)
def test_only_finite_decimals_are_amounts(value: Any) -> None:
    for function in (cost_usd, limit_usd):
        with pytest.raises(InvalidAmountError):
            function(value)


def test_amounts_stay_within_their_bounds() -> None:
    assert cost_usd(D(0)) == 0
    for function in (cost_usd, limit_usd):
        assert function(MAX_USD) == MAX_USD
        for outside in (
            -SMALLEST_USD,
            D("-1E-30"),
            D("1000000.000000000000000000000001"),
            D("1E+999"),
        ):
            with pytest.raises(InvalidAmountError):
                function(outside)


@pytest.mark.parametrize(
    ("value", "up", "down"),
    [
        # Fits exactly: neither direction changes it.
        ("0.12345678", "0.12345678", "0.12345678"),
        # The least bit above the last place.
        ("0.123456780000000000000000000001", "0.12345679", "0.12345678"),
        # Halfway and nearly the next one: never "to the nearest".
        ("0.123456785", "0.12345679", "0.12345678"),
        ("0.123456789999", "0.12345679", "0.12345678"),
    ],
)
def test_costs_round_up_and_limits_round_down(value: str, up: str, down: str) -> None:
    assert cost_usd(D(value)) == D(up)
    assert limit_usd(D(value)) == D(down)


def test_a_tiny_cost_is_not_free_and_a_tiny_limit_is_no_limit() -> None:
    assert cost_usd(D("1E-30")) == SMALLEST_USD
    assert limit_usd(SMALLEST_USD) == SMALLEST_USD
    for nothing in (D(0), D("0.000000009")):
        with pytest.raises(InvalidAmountError):
            limit_usd(nothing)


def test_stored_amounts_have_exactly_the_places_of_the_column() -> None:
    # More would be rounded to the nearest by PostgreSQL.
    assert cost_usd(D("0.1")).as_tuple().exponent == -8
    assert limit_usd(D(5)).as_tuple().exponent == -8


# --- Prices -----------------------------------------------------------------------


@pytest.mark.parametrize("field", RATE_FIELDS)
@pytest.mark.parametrize(
    "value",
    [
        *NOT_EXACT,
        D(0),
        D("-0.1"),
        D("0.0000001"),
        D("0.1234567"),
        MAX_PRICE_PER_MTOK + SMALLEST_PRICE,
        D("1E+500"),
    ],
    ids=repr,
)
def test_an_unusable_price_is_refused_in_every_field(field: str, value: Any) -> None:
    with pytest.raises(InvalidPriceError, match=f"^{field} "):
        dataclasses.replace(RATES, **{field: value})


@pytest.mark.parametrize("field", RATE_FIELDS)
def test_prices_at_the_bounds_are_accepted(field: str) -> None:
    # Trailing zeros are no extra places.
    for value in (SMALLEST_PRICE, MAX_PRICE_PER_MTOK, D("0.1000000000")):
        assert getattr(dataclasses.replace(RATES, **{field: value}), field) == value


@pytest.mark.parametrize("field", ["input_usd", "cached_input_usd", "cache_write_usd"])
def test_the_most_expensive_kind_of_input_counts(field: str) -> None:
    rates = dataclasses.replace(RATES, **{field: D(5)})

    assert rates.highest_input_usd == 5
    # 1,000,000 * 5 / 1,000,000, and one token of output.
    assert worst_case_usd(rates, input_tokens=1_000_000, output_tokens=1) == D(
        "5.000008"
    )


# --- The worst case ---------------------------------------------------------------


def test_the_worst_case_is_exact() -> None:
    assert worst_case_usd(RATES, input_tokens=1_000, output_tokens=1_000) == D("0.011")
    # Added up in floating point this would not be exact.
    tenth = TokenRates(
        input_usd=D("0.1"),
        cached_input_usd=D("0.1"),
        cache_write_usd=D("0.1"),
        output_usd=D("0.2"),
    )
    assert worst_case_usd(tenth, input_tokens=3, output_tokens=3) == D("0.0000009")


def test_the_worst_case_is_rounded_up_once_and_at_the_end() -> None:
    cheap = TokenRates(
        input_usd=SMALLEST_PRICE,
        cached_input_usd=SMALLEST_PRICE,
        cache_write_usd=SMALLEST_PRICE,
        output_usd=SMALLEST_PRICE,
    )
    # 2E-12 dollars: one smallest amount, not two (each part rounded alone).
    assert worst_case_usd(cheap, input_tokens=1, output_tokens=1) == SMALLEST_USD
    # Exactly one smallest amount, then a single token more.
    assert worst_case_usd(cheap, input_tokens=9_999, output_tokens=1) == SMALLEST_USD
    assert (
        worst_case_usd(cheap, input_tokens=10_000, output_tokens=1) == 2 * SMALLEST_USD
    )


def test_the_largest_call_at_the_highest_price_is_exact() -> None:
    top = MAX_PRICE_PER_MTOK - SMALLEST_PRICE
    rates = TokenRates(
        input_usd=top, cached_input_usd=top, cache_write_usd=top, output_usd=top
    )
    cost = worst_case_usd(rates, input_tokens=MAX_TOKENS, output_tokens=MAX_TOKENS)
    assert cost == D("199999.99998")


@pytest.mark.parametrize(
    "count", [0, -1, MAX_TOKENS + 1, True, 1.0, D(1), "1", None], ids=repr
)
def test_only_usable_token_counts_are_calculated_with(count: Any) -> None:
    with pytest.raises(InvalidAmountError):
        worst_case_usd(RATES, input_tokens=count, output_tokens=1)
    with pytest.raises(InvalidAmountError):
        worst_case_usd(RATES, input_tokens=1, output_tokens=count)


def test_a_changed_decimal_context_changes_no_result() -> None:
    """The context belongs to the thread; any library may have changed it."""
    rates = dataclasses.replace(RATES, cache_write_usd=D("3.123457"))
    tokens = {"input_tokens": 1_234_567, "output_tokens": 7_654_321}
    # (1,234,567 * 3.123457 + 7,654,321 * 8) / 1,000,000 = 65.090684938119
    expected = D("65.09068494")
    assert worst_case_usd(rates, **tokens) == expected
    with decimal.localcontext() as context:
        context.prec = 3
        context.rounding = decimal.ROUND_DOWN
        assert worst_case_usd(rates, **tokens) == expected
        assert cost_usd(D("123.456789011")) == D("123.45678902")
        assert limit_usd(D("123.456789019")) == D("123.45678901")
        assert dataclasses.replace(RATES, input_usd=D("1234.567891")).input_usd == D(
            "1234.567891"
        )


# --- What a person types ----------------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "value"),
    [("0.10", "0.10"), ("5", "5"), (" 1.25\n", "1.25"), (".5", "0.5"), ("5.", "5")],
)
def test_plain_numbers_are_read_exactly(typed: str, value: str) -> None:
    assert parse_usd(typed) == D(value)


@pytest.mark.parametrize(
    "typed",
    [
        "",
        " ",
        ".",
        "..",
        "1.2.3",
        "-1",
        "+1",
        "1e-1",
        "1E5",
        "NaN",
        "Infinity",
        "0,10",
        "1_000",
        "1 000",
        "$1",
        "0x1",
        # Digits, but not ours: Arabic-Indic, full-width, superscript.
        "\u0661\u0662",
        "\uff11",
        "\u00b2",
    ],
)
def test_anything_else_is_refused(typed: str) -> None:
    with pytest.raises(InvalidAmountError):
        parse_usd(typed)
