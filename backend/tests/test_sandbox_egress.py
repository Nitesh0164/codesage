"""The rules of the proxy, read from ``squid.conf`` and applied as Squid does it: the
first line that fits decides. The real Squid is asked in ``test_sandbox_docker.py``."""

import ipaddress
import re
from pathlib import Path

import pytest

from app.sandbox import specs

ROOT = Path(__file__).resolve().parents[2] / "egress-proxy"
LINES = [
    line.split()
    for line in (ROOT / "squid.conf").read_text("utf-8").splitlines()
    if line.strip() and not line.startswith("#")
]
PUBLIC = "151.101.0.223"


class Proxy:
    """Only the kinds of rules that are in the file. Another one raises an error."""

    def __init__(self) -> None:
        self.looked_up: list[str] = []
        self.address = PUBLIC

    def _fits(self, name: str, method: str, host: str, port: int) -> bool:
        if name == "all":
            return True
        results = []
        for _, _, kind, *values in [
            line for line in LINES if line[:2] == ["acl", name]
        ]:
            options = [value for value in values if value.startswith("-")]
            values = values[len(options) :]
            if kind == "method":
                results.append(method in values)
            elif kind == "port":
                results.append(str(port) in values)
            elif kind == "dstdomain":
                assert options == ["-n"]
                # With a dot in front it would mean every name below it.
                assert not any(value.startswith(".") for value in values)
                results.append(host.lower() in values)
            elif kind == "dstdom_regex":
                flags = re.IGNORECASE if "-i" in options else 0
                results.append(any(re.search(one, host, flags) for one in values))
            elif kind == "dst":
                self.looked_up.append(host)
                address = ipaddress.ip_address(self.address)
                results.append(
                    any(address in ipaddress.ip_network(one) for one in values)
                )
            else:
                raise AssertionError(kind)
        assert results, name
        return any(results)

    def allows(self, method: str, host: str, port: int) -> bool:
        for line in LINES:
            if line[0] != "http_access":
                continue
            _, decision, *names = line
            if all(
                self._fits(name.removeprefix("!"), method, host, port)
                is not name.startswith("!")
                for name in names
            ):
                return decision == "allow"
        raise AssertionError("no rule fits")


@pytest.mark.parametrize("host", ["pypi.org", "files.pythonhosted.org", "PyPI.org"])
def test_the_two_names_are_reached(host: str) -> None:
    assert Proxy().allows("CONNECT", host, 443)


@pytest.mark.parametrize(
    ("method", "host", "port"),
    [
        ("GET", "pypi.org", 443),
        ("GET", "pypi.org", 80),
        ("POST", "pypi.org", 443),
        ("PUT", "files.pythonhosted.org", 443),
        ("CONNECT", "pypi.org", 80),
        ("CONNECT", "pypi.org", 22),
        ("CONNECT", "pypi.org", 8443),
        ("CONNECT", "test.pypi.org", 443),
        ("CONNECT", "upload.pypi.org", 443),
        ("CONNECT", "pythonhosted.org", 443),
        ("CONNECT", "pypi.org.evil.test", 443),
        ("CONNECT", "evil-pypi.org", 443),
        ("CONNECT", "github.com", 443),
        ("CONNECT", "localhost", 443),
        ("CONNECT", "host.docker.internal", 443),
        ("CONNECT", "codesage_postgres", 5432),
        ("CONNECT", "metadata.google.internal", 443),
        ("CONNECT", "169.254.169.254", 443),
        ("GET", "169.254.169.254", 80),
        ("CONNECT", PUBLIC, 443),
        ("CONNECT", "2130706433", 443),
        ("CONNECT", "0x7f000001", 443),
        ("CONNECT", "[::1]", 443),
        ("CONNECT", "fd00::1", 443),
    ],
)
def test_everything_else_is_denied_without_asking_a_name_server(
    method: str, host: str, port: int
) -> None:
    proxy = Proxy()
    assert not proxy.allows(method, host, port)
    assert proxy.looked_up == []


@pytest.mark.parametrize(
    "address",
    [
        "0.0.0.0",  # noqa: S104
        "10.1.2.3",
        "100.100.100.200",
        "127.0.0.1",
        "169.254.169.254",
        "172.17.0.1",
        "172.31.255.255",
        "192.168.65.2",
        "198.18.0.1",
        "224.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "64:ff9b::a9fe:a9fe",
        "2002:7f00:1::",
        "fc00::1",
        "fd00:ec2::254",
        "fe80::1",
        "ff02::1",
    ],
)
def test_a_good_name_with_an_inner_address_is_denied(address: str) -> None:
    proxy = Proxy()
    proxy.address = address
    assert not proxy.allows("CONNECT", "pypi.org", 443)


def test_public_addresses_are_reached() -> None:
    for address in (PUBLIC, "172.32.0.1", "2a04:4e42::223"):
        proxy = Proxy()
        proxy.address = address
        assert proxy.allows("CONNECT", "pypi.org", 443)


def test_squid_would_take_this_for_all_of_ipv4() -> None:
    assert not any(value.startswith("::ffff") for line in LINES for value in line)


def test_allowed_is_the_last_but_one_and_the_end_is_no() -> None:
    rules = [line[1:] for line in LINES if line[0] == "http_access"]
    assert [rule[0] for rule in rules].count("allow") == 1
    assert rules[-1] == ["deny", "all"]


def test_nothing_is_kept_and_no_content_is_logged() -> None:
    settings = {line[0]: line[1:] for line in LINES}
    assert settings["cache"] == ["deny", "all"]
    assert "cache_dir" not in settings
    # No %ru (the address of a page), no %>h or %<h (headers), no %un (a user).
    codes = re.findall(r"%\S+", " ".join(settings["logformat"]))
    assert codes == ["%tg", "%>Hs", "%rm", "%>rd:%>rP", "%<st"]


def test_the_port_is_the_one_the_sandbox_asks() -> None:
    ports = [line[1] for line in LINES if line[0] == "http_port"]
    assert ports == [specs.PROXY.rpartition(":")[2]]


def test_the_image() -> None:
    text = (ROOT / "Dockerfile").read_text("utf-8")
    assert re.search(r"^FROM alpine:3\.23@sha256:[0-9a-f]{64}$", text, re.MULTILINE)
    assert re.search(r"^USER squid$", text, re.MULTILINE)
    assert "RUN squid -k parse" in text
