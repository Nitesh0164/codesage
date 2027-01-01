"""Orders of one customer."""

from dataclasses import dataclass

PAGE_SIZE = 20


@dataclass(frozen=True)
class Order:
    id: int
    total_cents: int


def newest_first(orders: list[Order]) -> list[Order]:
    return sorted(orders, key=lambda order: order.id, reverse=True)


def page_of(orders: list[Order], page: int) -> list[Order]:
    """The first page is number 1."""
    if page < 1:
        raise ValueError("there is no page before the first one")
    start = page * PAGE_SIZE
    return newest_first(orders)[start : start + PAGE_SIZE]
