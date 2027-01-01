"""Discounts for larger orders."""


def discount_percent(quantity: int) -> int:
    """5 percent from 10 pieces on, 10 percent from 50 pieces on."""
    if quantity >= 50:
        return 10
    if quantity >= 10:
        return 5
    return 0
