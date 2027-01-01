"""The test process itself may not leave this machine."""

import asyncio
import http.client
import importlib
import os
import socket

import pytest

import app.github  # noqa: F401 - it chooses the library
from support.network_guard import NetworkRefusedError, expecting_refusals, is_local

# For documentation (RFC 5737): nobody is there, even if the guard fails.
NOBODY = "192.0.2.1"


@pytest.mark.parametrize(
    ("host", "local"),
    [
        (None, True),
        ("", True),
        ("127.0.0.1", True),
        (b"127.0.0.1", True),
        ("::1", True),
        ("localhost", True),
        ("api.github.com", False),
        ("localhost.example.com", False),
        ("10.0.0.1", False),
        ("169.254.169.254", False),
        ("0.0.0.0", False),  # noqa: S104
        (b"\xff", False),
        (5, False),
    ],
)
def test_what_is_this_machine(host: object, local: bool) -> None:
    assert is_local(host) is local


@pytest.mark.parametrize("host", ["api.github.com", NOBODY])
async def test_every_way_out_is_closed(host: str) -> None:
    with expecting_refusals() as refused:
        with pytest.raises(NetworkRefusedError):
            socket.create_connection((host, 443), timeout=1)
        with pytest.raises(NetworkRefusedError):
            await asyncio.open_connection(host, 443)
        # Not ``httpx``: respx stands in for that one in every test.
        with pytest.raises(NetworkRefusedError):
            http.client.HTTPSConnection(host, timeout=1).connect()
    assert set(refused) == {host}


def test_github_is_asked_with_the_library_the_tests_stand_in_for() -> None:
    chosen = importlib.import_module("githubkit._httpx")

    assert os.environ["GITHUBKIT_HTTPX2_DISABLE_FLAG"] == "1"
    assert chosen.httpx.__name__ == "httpx"
