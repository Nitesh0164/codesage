"""No test reaches another machine.

GitHub is replaced by ``respx``, which stands in for the library ``httpx``. Once a
new dependency made githubkit use another library, and the tests asked the real
GitHub without anybody noticing at first. This guard does not depend on a
library: it listens to Python itself (an audit hook, PEP 578) for every look-up of
a name and every connection, and lets only this machine through.

What is refused is raised AND remembered, like in ``connection_guard``: the app may
catch the error, and the test must fail all the same. It stays on until the
process ends; an audit hook cannot be removed.

Not covered: other processes that a test starts.
"""

import asyncio
import functools
import ipaddress
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

_LOCAL_NAMES = frozenset({"localhost", "testserver"})

_unexpected: list[str] = []
_expected: list[list[str]] = []
_installed = False


class NetworkRefusedError(RuntimeError):
    """A test tried to reach another machine."""


def is_local(host: object) -> bool:
    if host is None or host == "":
        # Our own machine, for a server that listens.
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    if host.lower() in _LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def _check(host: object) -> None:
    if is_local(host):
        return
    (_expected[-1] if _expected else _unexpected).append(str(host))
    raise NetworkRefusedError(f"A test may not reach {host!s}.")


def _hook(event: str, args: tuple[Any, ...]) -> None:
    if event == "socket.getaddrinfo":
        _check(args[0])
    elif event in ("socket.connect", "socket.sendto"):
        address = args[1]
        # A text or bytes is the path of a socket on this machine.
        if isinstance(address, tuple):
            _check(address[0])


def install() -> None:
    """Calling it again changes nothing."""
    global _installed
    if _installed:
        return
    _installed = True
    sys.addaudithook(_hook)
    if sys.platform == "win32":
        # asyncio connects with a function of Windows there, past the hook.
        original = asyncio.IocpProactor.connect

        @functools.wraps(original)
        def connect(self: Any, conn: Any, address: Any) -> Any:
            _check(address[0])
            return original(self, conn, address)

        asyncio.IocpProactor.connect = connect  # type: ignore[method-assign]


def take_unexpected() -> tuple[str, ...]:
    taken = tuple(_unexpected)
    _unexpected.clear()
    return taken


@contextmanager
def expecting_refusals() -> Iterator[list[str]]:
    """For a test that provokes a refusal on purpose."""
    caught: list[str] = []
    _expected.append(caught)
    try:
        yield caught
    finally:
        _expected.pop()
