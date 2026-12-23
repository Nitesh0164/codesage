# egress-proxy

Placeholder. Built in Phase 9.2.

Will hold the Squid configuration for `codesage_egress_proxy`: the only way
out of the internal network `codesage_sandbox_egress`. Its allowlist is
exactly `pypi.org` and `files.pythonhosted.org` on port 443. Everything else
is denied, including cloud metadata (169.254.169.254), private ranges and the
host.
