"""Read a request body without trusting its size.

The body arrives in chunks. Counting while reading means an oversized
request is refused after at most ``limit`` bytes were held in memory,
whatever its Content-Length header claims (or if it has none).
"""

from fastapi import Request

from app.core.errors import BadRequestError, PayloadTooLargeError


async def read_limited_body(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.isdecimal():
            raise BadRequestError("Invalid Content-Length header.")
        if int(declared) > limit:
            # Refused before a single byte of the body is read.
            raise PayloadTooLargeError

    chunks: list[bytes] = []
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > limit:
            # The header lied, or there was none (chunked upload).
            raise PayloadTooLargeError
        chunks.append(chunk)
    return b"".join(chunks)
