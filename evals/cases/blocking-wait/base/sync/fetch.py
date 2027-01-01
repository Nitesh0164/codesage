"""Gets a document from the other side."""

from collections.abc import Awaitable, Callable


async def fetch(load: Callable[[], Awaitable[bytes]]) -> bytes:
    return await load()
