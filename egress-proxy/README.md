# egress-proxy

The Squid container `codesage_egress_proxy`: the only way out of the internal network
`codesage_sandbox_egress`. It opens tunnels to port 443 of exactly `pypi.org` and
`files.pythonhosted.org`. Everything else is denied: other names, subdomains, ports and
methods, addresses instead of names, cloud metadata, private ranges (IPv4 and IPv6) and
the host. It stores nothing and logs only time, answer, name, port and size.

The rules are in `squid.conf`, each with its reason.
`backend/tests/test_sandbox_egress.py` checks them without Squid;
`test_sandbox_docker.py` asks the real one.

It is the service `egress-proxy` of `docker-compose.yml`. No port is published.
In production a firewall rule on the host (chain `DOCKER-USER`) drops everything from
the sandbox network that does not go to this container. The proxy does not replace it.
