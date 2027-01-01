"""Sends messages."""

from collections.abc import Callable


def check_address(address: str) -> None:
    if "@" not in address or address != address.strip():
        raise ValueError("not an address")


def send(deliver: Callable[[str, str], None], address: str, text: str) -> None:
    check_address(address)
    deliver(address, text)
