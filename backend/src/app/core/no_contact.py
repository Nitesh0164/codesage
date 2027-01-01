"""Proof that a request never reached the provider.

An error alone proves nothing: a timeout, a dropped connection, a 429 or a 500
can all come after the provider did the work, and OpenAI does not say that
any of them is free. Only two errors are accepted, both from opening the
connection, before a single byte of the request leaves:

- the name of the server could not be resolved (``socket.gaierror``)
- the server refused the connection (``ConnectionRefusedError``)

Everything else, also a connection that timed out while it was being opened,
is treated as ambiguous and gets no proof.

The same two errors come from a database that is down. So they count only as
the reason of a ``ConnectError`` of httpcore, or of httpcore2, which the OpenAI
SDK uses: the HTTP library itself has to say that it was opening a connection.
Around it there may be the errors of the libraries above (httpx, httpx2, the
SDK).

The proof is worth something only if the error belongs to the FIRST attempt
of the call it is used for. So the client that makes the call must not retry
and must not follow redirects, and nothing but the call may stand in the
``try`` (PLAN.md, 4.3).
"""

import socket
from dataclasses import InitVar, dataclass

import httpcore
import httpcore2

NEVER_CONNECTED = "never_connected"

_CONNECTING = (httpcore.ConnectError, httpcore2.ConnectError)
_BEFORE_THE_FIRST_BYTE = (socket.gaierror, ConnectionRefusedError)
_SEAL = object()


@dataclass(frozen=True)
class NoContactProof:
    """Sealed: only ``prove_no_contact`` creates one. For one reservation."""

    reservation_id: int
    reason: str
    seal: InitVar[object]

    def __post_init__(self, seal: object) -> None:
        if seal is not _SEAL:
            raise TypeError("a NoContactProof is issued by prove_no_contact only")


def prove_no_contact(
    error: BaseException, reservation_id: int
) -> NoContactProof | None:
    """A proof, or None for everything that is not certain."""
    connecting = _connect_error(error)
    if connecting is None:
        return None
    # The connection pool of both raises the error again `from None`. That
    # hides the reason, but does not remove it: it is still the context.
    reason = connecting.__cause__ or connecting.__context__
    if reason is None or not _is_certain(reason, set()):
        return None
    return NoContactProof(reservation_id, NEVER_CONNECTED, _SEAL)


def _connect_error(error: BaseException) -> BaseException | None:
    """Follows `raise ... from` only. A context alone is what happened before,
    not the reason."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        if type(current) in _CONNECTING:
            return current
        seen.add(id(current))
        current = current.__cause__
    return None


def _is_certain(error: BaseException, seen: set[int]) -> bool:
    if id(error) in seen:
        return False
    seen.add(id(error))
    # `type(...) in`: a subclass somebody invents proves nothing.
    if type(error) in _BEFORE_THE_FIRST_BYTE:
        return True
    if isinstance(error, BaseExceptionGroup):
        # Several addresses were tried. Every one has to have failed so.
        return all(_is_certain(one, seen) for one in error.exceptions)
    # anyio wraps what happened in an OSError of no particular kind. Behind any
    # other error, a timeout for example, a refusal proves nothing.
    cause = error.__cause__
    return type(error) is OSError and cause is not None and _is_certain(cause, seen)
