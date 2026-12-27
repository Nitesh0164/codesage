"""Is a state-changing request really made by CodeSage's own pages?

Cross-site request forgery (CSRF): the browser attaches the session cookie
to every request that goes to CodeSage, also to one that a page on ANOTHER
site triggers. That page cannot read the answer, but a request that changes
something has already done its damage by then.

Every request with a method other than GET, HEAD or OPTIONS, made with a
session, must pass three checks, in this order:

1. ``Origin``: if the browser says where the request comes from, it must be
   CodeSage's own address. Browsers set this header themselves; a page
   cannot forge it.
2. ``Sec-Fetch-Site``: if the browser says "cross-site", refuse.
3. ``X-CSRF-Token``: must be the token that belongs to this session (see
   ``session_tokens``). A page on another site cannot read it, and a plain
   HTML form cannot set a custom header at all.

Checks 1 and 2 are additional; 3 is the one that must always pass. The
token is accepted from the header only: never from the query string, a form
field or a cookie. The session cookie is ``SameSite=Lax`` on top.
"""

import hmac
from collections.abc import Sequence
from enum import StrEnum
from urllib.parse import urlsplit

from app.auth.session_tokens import is_well_formed

HEADER_NAME = "X-CSRF-Token"

# Methods that, by the rules of HTTP, change nothing. Every other method
# (POST, PUT, PATCH, DELETE and anything unknown) is checked.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

_DEFAULT_PORTS = {"http": 80, "https": 443}


class CsrfProblem(StrEnum):
    ORIGIN = "origin"
    FETCH_SITE = "fetch_site"
    MISSING = "missing"
    MISMATCH = "mismatch"


def check_request(
    *,
    expected_token: str,
    presented: Sequence[str],
    origins: Sequence[str],
    fetch_sites: Sequence[str],
    allowed_origin: str,
) -> CsrfProblem | None:
    """``None`` if the request passes. Each argument that comes from a
    header is the list of ALL values sent under that name: a repeated
    header is never resolved by picking one of them."""
    if origins and (len(origins) > 1 or not same_origin(origins[0], allowed_origin)):
        return CsrfProblem.ORIGIN
    if any(value.strip().lower() == "cross-site" for value in fetch_sites):
        return CsrfProblem.FETCH_SITE
    if not presented or not presented[0]:
        return CsrfProblem.MISSING
    if len(presented) > 1 or not is_well_formed(presented[0]):
        return CsrfProblem.MISMATCH
    # Constant time: how long the comparison takes must not tell an attacker
    # how many leading characters were right.
    if not hmac.compare_digest(presented[0], expected_token):
        return CsrfProblem.MISMATCH
    return None


def same_origin(origin: str, allowed_origin: str) -> bool:
    """Same scheme, host and port. ``https://x`` equals ``https://x:443``."""
    ours = _origin_parts(allowed_origin)
    return ours is not None and _origin_parts(origin) == ours


def _origin_parts(value: str) -> tuple[str, str, int] | None:
    # An Origin header is "scheme://host[:port]" and nothing else. The
    # browser sends the word "null" for sandboxed or opaque contexts.
    if not value.isascii() or not value.isprintable() or " " in value:
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = parts.hostname
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.path or parts.query or parts.fragment:
        return None
    return scheme, host, port or _DEFAULT_PORTS[scheme]
