"""Sends messages."""

from collections.abc import Callable


def send(deliver: Callable[[str, str], None], address: str, text: str) -> None:
    if "@" not in address or address != address.strip():
        raise ValueError("not an address")
    deliver(address, text)
