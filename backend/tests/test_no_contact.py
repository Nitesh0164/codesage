"""The proof that a request never left (``app.core.no_contact``).

First with the real HTTP library and a port nobody listens on, so the shape of
the errors is not our own idea of it. Nothing leaves this machine.
"""

import socket
from collections.abc import Iterator
from typing import Any

import httpcore
import httpcore2
import httpx
import httpx2
import pytest
import respx

from app.core.no_contact import (
    NEVER_CONNECTED,
    NoContactProof,
    prove_no_contact,
)

RESERVATION = 7


class SdkError(Exception):
    """How a library above the HTTP library reports a failure."""


class InventedRefusal(ConnectionRefusedError):
    pass


class InventedConnectError(httpcore.ConnectError):
    pass


class InventedConnectError2(httpcore2.ConnectError):
    pass


def _caused_by(error: BaseException, cause: BaseException) -> BaseException:
    error.__cause__ = cause
    return error


def _connecting(reason: BaseException) -> BaseException:
    return _caused_by(httpcore.ConnectError("failed"), reason)


def _connecting2(reason: BaseException) -> BaseException:
    return _caused_by(httpcore2.ConnectError("failed"), reason)


def _refused() -> ConnectionRefusedError:
    return ConnectionRefusedError("refused")


def _unknown_name() -> socket.gaierror:
    return socket.gaierror(-2, "unknown name")


# --- The real library -------------------------------------------------------------


@pytest.fixture
def closed_port(http_mock: respx.MockRouter) -> Iterator[int]:
    """Taken, so nobody else gets it, but nobody listens."""
    for host in ("127.0.0.1", "localhost"):
        http_mock.route(host=host).pass_through()
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        yield int(taken.getsockname()[1])


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
async def test_a_refused_connection_of_httpx_is_a_proof(
    closed_port: int, host: str
) -> None:
    # localhost can stand for two addresses; then both were tried.
    async with httpx.AsyncClient(trust_env=False, timeout=20) as client:
        with pytest.raises(httpx.ConnectError) as caught:
            await client.post(f"http://{host}:{closed_port}/", content=b"x")

    proof = prove_no_contact(caught.value, RESERVATION)
    assert proof is not None
    assert (proof.reservation_id, proof.reason) == (RESERVATION, NEVER_CONNECTED)
    # Also below the error of an SDK.
    above = _caused_by(SdkError("connection error"), caught.value)
    assert prove_no_contact(above, RESERVATION) == proof


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
async def test_a_refused_connection_of_httpx2_is_a_proof(
    closed_port: int, host: str
) -> None:
    """The library below the OpenAI SDK, with a ConnectError of its own."""
    async with httpx2.AsyncClient(trust_env=False, timeout=20) as client:
        with pytest.raises(httpx2.ConnectError) as caught:
            await client.post(f"http://{host}:{closed_port}/", content=b"x")

    assert prove_no_contact(caught.value, RESERVATION) is not None


async def test_a_connection_that_was_opened_and_timed_out_is_no_proof(
    http_mock: respx.MockRouter,
) -> None:
    """The server took the connection, and may have read the request."""
    http_mock.route(host="127.0.0.1").pass_through()
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        async with httpx.AsyncClient(trust_env=False, timeout=0.3) as client:
            with pytest.raises(httpx.TimeoutException) as caught:
                await client.post(f"http://127.0.0.1:{port}/", content=b"x")

    assert prove_no_contact(caught.value, RESERVATION) is None


# --- Certain ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        _connecting(_refused()),
        _connecting(_unknown_name()),
        _connecting2(_refused()),
        _connecting2(_unknown_name()),
        # How anyio reports it: a plain OSError around the reasons.
        _connecting(_caused_by(OSError("all attempts failed"), _refused())),
        _connecting(
            _caused_by(
                OSError("all attempts failed"),
                ExceptionGroup("every address", [_refused(), _refused()]),
            )
        ),
        _caused_by(SdkError(), _caused_by(SdkError(), _connecting(_refused()))),
    ],
    ids=repr,
)
def test_a_connection_that_was_never_opened_is_a_proof(error: BaseException) -> None:
    proof = prove_no_contact(error, RESERVATION)

    assert type(proof) is NoContactProof
    assert (proof.reservation_id, proof.reason) == (RESERVATION, NEVER_CONNECTED)


@pytest.mark.parametrize("kind", [httpcore.ConnectError, httpcore2.ConnectError])
def test_a_connect_error_raised_again_from_none_keeps_its_reason(
    kind: type[Exception],
) -> None:
    error = kind("failed")
    error.__context__ = _refused()
    error.__suppress_context__ = True

    assert prove_no_contact(error, RESERVATION) is not None


# --- Everything else --------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [_refused(), _unknown_name(), _caused_by(SdkError(), _refused())],
    ids=repr,
)
def test_without_the_http_library_it_is_no_proof(error: BaseException) -> None:
    """The same errors come from a database that is down, after the call."""
    assert prove_no_contact(error, RESERVATION) is None


@pytest.mark.parametrize(
    "reason",
    [
        # The parent of both certain ones. (With the number of a refusal Python
        # would make a ConnectionRefusedError of it.)
        OSError("something"),
        ConnectionError(),
        ConnectionResetError(),
        ConnectionAbortedError(),
        BrokenPipeError(),
        TimeoutError(),
        InventedRefusal(),
        SdkError("connection refused"),
        # A refusal BEHIND something ambiguous: an earlier attempt, perhaps.
        _caused_by(TimeoutError(), _refused()),
        _caused_by(ConnectionResetError(), _refused()),
        # One address refused, the other may have received the request.
        ExceptionGroup("addresses", [_refused(), TimeoutError()]),
        ExceptionGroup(
            "nested", [_refused(), ExceptionGroup("", [OSError(), _refused()])]
        ),
    ],
    ids=repr,
)
def test_an_ambiguous_reason_is_no_proof(reason: BaseException) -> None:
    assert prove_no_contact(_connecting(reason), RESERVATION) is None
    assert prove_no_contact(_connecting2(reason), RESERVATION) is None


@pytest.mark.parametrize(
    "error",
    [
        httpcore.ReadError(),
        httpcore.WriteError(),
        httpcore.ConnectTimeout(),
        httpcore.RemoteProtocolError(),
        InventedConnectError(),
        httpcore2.ReadError(),
        httpcore2.WriteError(),
        httpcore2.NetworkError(),
        httpcore2.ConnectTimeout(),
        httpcore2.RemoteProtocolError(),
        InventedConnectError2(),
        httpx2.ConnectError("not the one that opens connections"),
    ],
    ids=repr,
)
def test_only_a_connect_error_counts(error: BaseException) -> None:
    assert prove_no_contact(_caused_by(error, _refused()), RESERVATION) is None


def test_a_connect_error_without_a_reason_is_no_proof() -> None:
    assert prove_no_contact(httpcore.ConnectError("refused"), RESERVATION) is None


def test_what_happened_before_is_not_the_reason() -> None:
    """A first attempt was refused; the second one failed otherwise."""
    error = SdkError("the second attempt")
    error.__context__ = _connecting(_refused())
    assert prove_no_contact(error, RESERVATION) is None

    # Nor below the connect error: only its own context counts.
    inner = OSError("something")
    inner.__context__ = _refused()
    assert prove_no_contact(_connecting(inner), RESERVATION) is None


def test_a_circle_of_causes_ends_and_proves_nothing() -> None:
    first, second = SdkError("1"), SdkError("2")
    first.__cause__, second.__cause__ = second, first
    assert prove_no_contact(first, RESERVATION) is None
    assert prove_no_contact(_connecting(first), RESERVATION) is None


@pytest.mark.parametrize("seal", [None, object(), True, "seal"], ids=repr)
def test_nobody_else_can_write_a_proof(seal: Any) -> None:
    with pytest.raises(TypeError, match="prove_no_contact only"):
        NoContactProof(RESERVATION, NEVER_CONNECTED, seal)
