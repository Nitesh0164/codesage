"""Discounts for larger orders."""

# Pieces, percent. The largest one first.
TIERS = ((50, 10), (10, 5))


def discount_percent(quantity: int) -> int:
    """5 percent from 10 pieces on, 10 percent from 50 pieces on."""
    for pieces, percent in TIERS:
        if quantity > pieces:
            return percent
    return 0
