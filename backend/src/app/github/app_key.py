"""The GitHub App's private key: loading it safely and signing with it.

The key is the App's identity. Whoever holds it can act as CodeSage on every
repository the App is installed on, so the rules here are strict:

- the settings hold only the PATH of the key file, never its content;
- the file must live OUTSIDE the repository, so it cannot be committed;
- the key is read once, kept in memory as a key object, and wrapped in a
  class that cannot be printed or pickled;
- no error message contains key material or the library's own message.
"""

import os
import stat
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, NoReturn

import jwt
import structlog
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from app.github.errors import GitHubAppKeyError

log = structlog.get_logger(__name__)

SETTING_NAME = "GITHUB_APP_PRIVATE_KEY_PATH"

# GitHub generates 2048-bit keys. Anything smaller is not a GitHub App key.
MIN_RSA_KEY_BITS = 2048

# A 4096-bit RSA key in PEM form is about 3.3 kB. A much larger file is not
# a key, and there is no reason to read it into memory.
MAX_KEY_FILE_BYTES = 16 * 1024

# GitHub accepts App JWTs signed with RS256 only.
JWT_ALGORITHM = "RS256"


class AppPrivateKey:
    """An RSA private key that can sign, but cannot be shown.

    There is deliberately no method that returns the key or its PEM text.
    """

    __slots__ = ("_key",)

    def __init__(self, key: RSAPrivateKey) -> None:
        self._key = key

    @property
    def bits(self) -> int:
        return self._key.key_size

    def sign_jwt(self, claims: Mapping[str, Any]) -> str:
        """Return a signed JWT (header.payload.signature) for these claims."""
        return jwt.encode(dict(claims), self._key, algorithm=JWT_ALGORITHM)

    def __repr__(self) -> str:
        # Also what a debugger, a log call or an f-string would show.
        return "AppPrivateKey(<hidden>)"

    def __reduce__(self) -> NoReturn:
        # pickle would serialise the key, e.g. into a job queue or a cache.
        raise TypeError("AppPrivateKey cannot be pickled")


def discover_repository_roots(starts: Iterable[Path] | None = None) -> list[Path]:
    """Find the git working tree(s) this process runs from.

    Walks up from the working directory and from this file until a ``.git``
    entry is found. In the production container there is none, so the list
    is empty there.
    """
    if starts is None:
        starts = (Path.cwd(), Path(__file__))
    roots: list[Path] = []
    for start in starts:
        resolved = start.resolve()
        for candidate in (resolved, *resolved.parents):
            if (candidate / ".git").exists():
                if candidate not in roots:
                    roots.append(candidate)
                break
    return roots


def load_app_private_key(
    path: Path, repository_roots: Iterable[Path] | None = None
) -> AppPrivateKey:
    """Read and validate the key file. Raises ``GitHubAppKeyError``."""
    expanded = path.expanduser()
    if not expanded.is_absolute():
        # A relative path would depend on the directory the app starts in.
        raise GitHubAppKeyError(f"{SETTING_NAME} must be an absolute path.")

    # 1. Resolve FIRST: follow symbolic links and remove `..` parts, so the
    #    location check below judges where the file really is, not how the
    #    path was written. `strict=True` also proves that it exists.
    try:
        resolved = expanded.resolve(strict=True)
    except OSError:
        raise GitHubAppKeyError(
            f"The file {SETTING_NAME} points to does not exist or cannot be read."
        ) from None

    # 2. Refuse a key inside the repository: one `git add -f` away from a
    #    public leak. The written path is checked as well, so a link INSIDE
    #    the repository that points to a key outside is refused too.
    if repository_roots is None:
        repository_roots = discover_repository_roots()
    written = Path(os.path.abspath(expanded))
    for root in repository_roots:
        real_root = root.resolve()
        if resolved.is_relative_to(real_root) or written.is_relative_to(real_root):
            raise GitHubAppKeyError(
                f"{SETTING_NAME} points inside the repository. Keep the private "
                "key in a folder outside the project."
            )

    try:
        file_stat = resolved.stat()
        if not stat.S_ISREG(file_stat.st_mode):
            raise GitHubAppKeyError(f"{SETTING_NAME} must point to a file.")
        if file_stat.st_size > MAX_KEY_FILE_BYTES:
            raise GitHubAppKeyError(f"{SETTING_NAME} is too large to be a key file.")
        pem = resolved.read_bytes()
    except OSError:
        raise GitHubAppKeyError(
            f"The file {SETTING_NAME} points to does not exist or cannot be read."
        ) from None

    # 3. Parse. Whatever the library says about a bad file is dropped
    #    (`from None`): its message could quote part of the content.
    try:
        key = load_pem_private_key(pem, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise GitHubAppKeyError(
            f"{SETTING_NAME} is not an unencrypted PEM private key."
        ) from None
    if not isinstance(key, RSAPrivateKey):
        raise GitHubAppKeyError(f"{SETTING_NAME} must be an RSA private key.")
    if key.key_size < MIN_RSA_KEY_BITS:
        raise GitHubAppKeyError(
            f"{SETTING_NAME} must be an RSA key of at least {MIN_RSA_KEY_BITS} bits."
        )

    # 4. On Linux and macOS, warn if other users of the machine can read the
    #    file. (Windows permissions do not map onto these mode bits.)
    if os.name == "posix" and stat.S_IMODE(file_stat.st_mode) & 0o077:
        log.warning(
            "github_app_key_file_readable_by_others",
            mode=oct(stat.S_IMODE(file_stat.st_mode)),
        )

    return AppPrivateKey(key)
