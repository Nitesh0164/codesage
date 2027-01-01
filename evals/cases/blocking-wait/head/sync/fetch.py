"""Gets a document from the other side."""

import time
from collections.abc import Awaitable, Callable

ATTEMPTS = 3


async def fetch(load: Callable[[], Awaitable[bytes]]) -> bytes:
    for attempt in range(1, ATTEMPTS):
        try:
            return await load()
        except ConnectionError:
            time.sleep(2 * attempt)
    return await load()
