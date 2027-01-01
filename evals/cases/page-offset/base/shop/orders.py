"""Orders of one customer."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Order:
    id: int
    total_cents: int


def newest_first(orders: list[Order]) -> list[Order]:
    return sorted(orders, key=lambda order: order.id, reverse=True)
