"""Downloads one file."""

from net.client import Client
from net.settings import CONNECT_TIMEOUT_MS


def download(client: Client, address: str) -> bytes:
    client.connect(address, timeout_seconds=CONNECT_TIMEOUT_MS / 1_000)
    return client.read_all()
