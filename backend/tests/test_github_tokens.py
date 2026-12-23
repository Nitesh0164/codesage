"""Token scope and cache keys. Pure logic: no Redis, no HTTP.

The rule under test: tokens with different repository or permission scopes
must never share a cache entry, and equal scopes must always share one.
"""

import itertools
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr

from app.github.token_cache import KEY_PREFIX, cache_key
from app.github.tokens import UNRESTRICTED, InstallationToken, TokenScope

NOW = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)

# Scopes that all mean something different.
DISTINCT_SCOPES = [
    UNRESTRICTED,
    TokenScope.of(repository_ids=[1]),
    TokenScope.of(repository_ids=[2]),
    TokenScope.of(repository_ids=[1, 2]),
    TokenScope.of(repository_ids=[12]),
    TokenScope.of(permissions={"contents": "read"}),
    TokenScope.of(permissions={"contents": "write"}),
    TokenScope.of(permissions={"pull_requests": "read"}),
    TokenScope.of(permissions={"contents": "read", "pull_requests": "write"}),
    TokenScope.of(repository_ids=[1], permissions={"contents": "read"}),
    TokenScope.of(repository_ids=[1], permissions={"contents": "write"}),
    TokenScope.of(repository_ids=[2], permissions={"contents": "read"}),
]


def test_every_distinct_scope_gets_its_own_cache_key() -> None:
    keys = [cache_key(42, scope) for scope in DISTINCT_SCOPES]

    assert len(set(keys)) == len(DISTINCT_SCOPES)
    for first, second in itertools.combinations(DISTINCT_SCOPES, 2):
        assert first != second
        assert first.fingerprint() != second.fingerprint()


def test_same_scope_gives_the_same_key_whatever_the_order() -> None:
    first = TokenScope.of(
        repository_ids=[3, 1, 2],
        permissions={"pull_requests": "write", "contents": "read"},
    )
    second = TokenScope.of(
        repository_ids=(2, 3, 1, 1),
        permissions={"contents": "read", "pull_requests": "write"},
    )

    assert first == second
    assert cache_key(42, first) == cache_key(42, second)


def test_same_scope_on_another_installation_gets_another_key() -> None:
    scope = TokenScope.of(repository_ids=[1])

    assert cache_key(42, scope) != cache_key(43, scope)
    # Installation 4 must not be a prefix match for installation 42.
    assert not cache_key(42, scope).startswith(f"{KEY_PREFIX}:4:")


def test_cache_key_contains_no_repository_or_permission_details() -> None:
    scope = TokenScope.of(repository_ids=[987654321], permissions={"contents": "write"})
    key = cache_key(42, scope)

    assert key == f"{KEY_PREFIX}:42:{scope.fingerprint()}"
    assert len(scope.fingerprint()) == 64
    assert "987654321" not in key
    assert "contents" not in key


def test_unrestricted_scope_sends_no_request_body() -> None:
    assert UNRESTRICTED.is_unrestricted
    assert UNRESTRICTED.request_body() == {}
    assert UNRESTRICTED.to_dict() == {"repository_ids": None, "permissions": None}


def test_restricted_scope_sends_sorted_restrictions() -> None:
    scope = TokenScope.of(repository_ids=[9, 3], permissions={"contents": "read"})

    assert not scope.is_unrestricted
    assert scope.request_body() == {
        "repository_ids": [3, 9],
        "permissions": {"contents": "read"},
    }
    assert TokenScope.of(repository_ids=[5]).request_body() == {"repository_ids": [5]}


@pytest.mark.parametrize(
    ("repository_ids", "permissions", "message"),
    [
        # Empty would mean "no restriction" to GitHub: the opposite of intent.
        ([], None, "must not be empty"),
        (None, {}, "must not be empty"),
        ([0], None, "positive integers"),
        ([-1], None, "positive integers"),
        ([True], None, "positive integers"),
        (["1"], None, "positive integers"),
        (range(1, 502), None, "at most 500"),
        (None, {"contents": "owner"}, "read, write or admin"),
        (None, {"Contents": "read"}, "invalid permission name"),
        (None, {"contents; drop": "read"}, "invalid permission name"),
    ],
)
def test_invalid_scopes_are_refused(
    repository_ids: object, permissions: object, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        TokenScope.of(repository_ids, permissions)  # type: ignore[arg-type]


def test_scope_is_immutable_and_hashable() -> None:
    scope = TokenScope.of(repository_ids=[1])

    with pytest.raises(AttributeError):
        scope.repository_ids = frozenset({2})  # type: ignore[misc]
    assert len({scope, TokenScope.of(repository_ids=[1])}) == 1


def test_token_never_shows_its_value() -> None:
    # DUMMY, TEST-ONLY VALUE: a recognisable string that must not be printed.
    value = "dummy-installation-credential-0001"
    token = InstallationToken(
        installation_id=42,
        scope=UNRESTRICTED,
        token=SecretStr(value),
        expires_at=NOW + timedelta(hours=1),
    )

    assert value not in repr(token)
    assert value not in str(token)
    assert value not in f"{token}"
    assert token.token.get_secret_value() == value
    assert token.remaining(NOW) == timedelta(hours=1)
