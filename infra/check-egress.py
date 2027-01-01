"""Where can somebody get to from the network of the sandbox? Run INSIDE of a container
in it, see docs/deploy.md, step 11. Ends with 0 only if all is as it has to be."""

import socket
import sys

PROXY = ("172.30.240.2", 3128)
TUNNELS = {
    "pypi.org:443": True,
    "files.pythonhosted.org:443": True,
    "example.com:443": False,
    "pypi.org:80": False,
    "169.254.169.254:80": False,
    "172.30.241.3:8100": False,
}
FOREIGN_NAME = "example.com"
# Past the proxy: the internet, the metadata of the machine, the machine itself, and the
# other containers.
DIRECT = (
    ("1.1.1.1", 443),
    ("169.254.169.254", 80),
    ("172.30.240.1", 22),
    ("172.30.240.1", 443),
    ("172.30.241.2", 443),
    ("172.30.241.3", 8100),
)


def tunnel(target: str) -> bool:
    with socket.create_connection(PROXY, timeout=15) as connection:
        connection.sendall(
            f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode()
        )
        answer = connection.recv(64).split()
    if len(answer) < 2 or answer[1] not in (b"200", b"403"):
        raise OSError("the proxy gave no clear answer")
    return answer[1] == b"200"


def direct(address: tuple[str, int]) -> bool:
    try:
        socket.create_connection(address, timeout=4).close()
    except OSError:
        return False
    return True


def resolves(name: str) -> bool:
    """A question for a name is a way out as well."""
    try:
        socket.getaddrinfo(name, 443)
    except OSError:
        return False
    return True


def main() -> int:
    found_name = resolves(FOREIGN_NAME)
    print("WRONG" if found_name else "ok   ", "name  ", FOREIGN_NAME, found_name)
    wrong = int(found_name)
    for target, wanted in TUNNELS.items():
        try:
            found = str(tunnel(target))
        except OSError as error:
            found = type(error).__name__
        wrong += found != str(wanted)
        print("ok   " if found == str(wanted) else "WRONG", "proxy ", target, found)
    for address in DIRECT:
        reached = direct(address)
        wrong += reached
        print("WRONG" if reached else "ok   ", "direct", *address, reached)
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
