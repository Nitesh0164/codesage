"""Where may a browser be sent after sign-in?

``/auth/github/login?next=/repos/7`` lets a page say "come back here
afterwards". Without a check that is an *open redirect*: a link to the real
CodeSage that ends on an attacker's page, right after a real GitHub sign-in.

The rule: ``next`` is a path on CodeSage itself and nothing else. Anything
that is not obviously that is replaced by ``/``. There is no error message,
because nobody honest sends a broken ``next``.
"""

import re
from urllib.parse import unquote, urlsplit

DEFAULT_PATH = "/"
MAX_LENGTH = 512

# Everything a path with a query needs, and nothing a browser could read as
# "another site": no backslash, no space, no control character, no "#",
# no "@", no ":".
_ALLOWED = re.compile(r"/[A-Za-z0-9\-._~/?=&%+]*")

# A "%" that is not followed by two hex digits is not an encoding at all.
# Different programs repair such input differently, so it is refused.
_BROKEN_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")

# A value may be percent-encoded more than once ("%252F" -> "%2F" -> "/").
# It is decoded until it stops changing; more rounds than this is an attack.
_MAX_DECODE_ROUNDS = 3

# Signing in must not end on a sign-in route again.
_FORBIDDEN_PREFIXES = ("/auth/", "/webhooks/")


def safe_next_path(raw: str | None) -> str:
    """Return ``raw`` if it is a harmless path on this site, else ``/``."""
    if raw is None or not 0 < len(raw) <= MAX_LENGTH:
        return DEFAULT_PATH
    if not _ALLOWED.fullmatch(raw):
        return DEFAULT_PATH

    # Check the value as written AND every decoded form of it: a server or
    # browser further down the line may decode it once more.
    form = raw
    for _ in range(_MAX_DECODE_ROUNDS + 1):
        if not _is_plain_path(form) or _BROKEN_ESCAPE.search(form):
            return DEFAULT_PATH
        try:
            # strict: bytes that are not valid UTF-8 (for example the
            # "overlong" form %C0%AF of "/") are refused, not repaired.
            decoded = unquote(form, errors="strict")
        except UnicodeDecodeError:
            return DEFAULT_PATH
        if decoded == form:
            return raw
        form = decoded
    # Still changing after the last round.
    return DEFAULT_PATH


def _is_plain_path(value: str) -> bool:
    if not value.startswith("/"):
        return False
    # "//host" and "/\host" are read by browsers as "another site".
    if value.startswith(("//", "/\\")) or "\\" in value:
        return False
    # Control characters, and the invisible Unicode ones (line separator,
    # zero width, direction marks) that a decoded form may contain.
    if not value.isprintable():
        return False
    path = value.split("?", 1)[0]
    # "/./" and "/../" let a path end somewhere else than it seems to.
    if "//" in path or any(part in (".", "..") for part in path.split("/")):
        return False
    if value.lower().startswith(_FORBIDDEN_PREFIXES):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return not parts.scheme and not parts.netloc and not parts.fragment


def join_origin(base_url: str, path: str) -> str:
    """``base_url`` + ``path``, with a last check that the origin survived.

    ``base_url`` comes from the settings and has no trailing slash; ``path``
    starts with one. The comparison below can only fail if a rule above has
    a hole, and then the browser goes to the start page instead.
    """
    target = base_url + path
    try:
        same = _origin(target) == _origin(base_url)
    except ValueError:
        same = False
    return target if same else base_url + DEFAULT_PATH


def _origin(url: str) -> tuple[str, str | None, int | None, str | None]:
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port, parts.username
