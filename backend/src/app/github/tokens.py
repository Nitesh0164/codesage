"""Installation tokens and their scope.

An *installation token* is what CodeSage uses to act on a repository: read a
pull request, post a review. GitHub issues it for ONE installation (one
account that installed the App) and it expires after one hour.

A token can be narrowed when it is requested:

- to some of the installation's repositories (``repository_ids``), and
- to some of the App's permissions, or a lower level (``permissions``).

That narrowing is the token's *scope*. Two tokens with different scopes are
different credentials, even for the same installation, and must never be
confused: a job that asked for read access to one repository must never be
handed a token that can write to all of them. ``TokenScope`` therefore is
part of every cache key (see ``token_cache.py``).
"""

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pydantic import SecretStr

# GitHub allows at most 500 repositories in one token request.
MAX_SCOPE_REPOSITORIES = 500

PERMISSION_LEVELS = frozenset({"read", "write", "admin"})
_PERMISSION_NAME = re.compile(r"[a-z][a-z_]{0,63}")


@dataclass(frozen=True)
class TokenScope:
    """What a token is limited to. ``None`` means "not limited".

    Stored in a canonical form (a frozenset and a sorted tuple), so two
    scopes that mean the same thing are equal, whatever order the caller
    listed the repositories or permissions in.
    """

    repository_ids: frozenset[int] | None = None
    permissions: tuple[tuple[str, str], ...] | None = None

    @classmethod
    def of(
        cls,
        repository_ids: Iterable[int] | None = None,
        permissions: Mapping[str, str] | None = None,
    ) -> "TokenScope":
        """Build a validated scope from plain values."""
        ids: frozenset[int] | None = None
        if repository_ids is not None:
            ids = frozenset(repository_ids)
            # An empty list would not mean "no repositories" to GitHub; it
            # would mean "no restriction". Refuse the ambiguity.
            if not ids:
                raise ValueError("repository_ids must not be empty")
            if len(ids) > MAX_SCOPE_REPOSITORIES:
                raise ValueError(
                    f"at most {MAX_SCOPE_REPOSITORIES} repositories per token"
                )
            # `type(x) is int` also rejects True/False, which are ints.
            if any(type(repo_id) is not int or repo_id <= 0 for repo_id in ids):
                raise ValueError("repository ids must be positive integers")

        levels: tuple[tuple[str, str], ...] | None = None
        if permissions is not None:
            if not permissions:
                raise ValueError("permissions must not be empty")
            for name, level in permissions.items():
                if not _PERMISSION_NAME.fullmatch(name):
                    raise ValueError("invalid permission name")
                if level not in PERMISSION_LEVELS:
                    raise ValueError("permission level must be read, write or admin")
            levels = tuple(sorted(permissions.items()))

        return cls(repository_ids=ids, permissions=levels)

    @property
    def is_unrestricted(self) -> bool:
        return self.repository_ids is None and self.permissions is None

    def to_dict(self) -> dict[str, Any]:
        """Canonical plain form: sorted, with ``None`` kept as ``None``."""
        return {
            "repository_ids": (
                None if self.repository_ids is None else sorted(self.repository_ids)
            ),
            "permissions": (
                None if self.permissions is None else dict(self.permissions)
            ),
        }

    def request_body(self) -> dict[str, Any]:
        """The JSON body for GitHub: only the restrictions that are set."""
        return {key: value for key, value in self.to_dict().items() if value}

    def fingerprint(self) -> str:
        """A fixed-length id of this scope, used inside the cache key.

        SHA-256 of the canonical JSON. The same scope always gives the same
        fingerprint; a different repository list or permission gives a
        different one. A hash keeps the key short even for 500 repositories.
        """
        canonical = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


#: The scope "everything this installation was granted".
UNRESTRICTED = TokenScope()


@dataclass(frozen=True)
class InstallationToken:
    """An installation token together with what it is valid for.

    ``token`` is a ``SecretStr``: printing this object shows ``**********``.
    Code that really needs the value calls ``token.get_secret_value()``.
    """

    installation_id: int
    scope: TokenScope
    token: SecretStr
    expires_at: datetime

    def remaining(self, now: datetime) -> timedelta:
        return self.expires_at - now
