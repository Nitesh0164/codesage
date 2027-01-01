"""The connection."""

from typing import Protocol


class Client(Protocol):
    def connect(self, address: str, *, timeout_seconds: float) -> None: ...

    def read_all(self, *, timeout_seconds: float | None = None) -> bytes: ...
