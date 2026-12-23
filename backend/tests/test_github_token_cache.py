"""The installation-token cache against the real (throwaway) test Redis."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr
from redis.asyncio import Redis

from app.github.token_cache import (
    EPOCH_PREFIX,
    EPOCH_TTL,
    KEY_PREFIX,
    REFRESH_MARGIN,
    InstallationTokenCache,
    cache_key,
    epoch_key,
)
from app.github.tokens import UNRESTRICTED, InstallationToken, TokenScope

NOW = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
ONE_REPO = TokenScope.of(repository_ids=[1])
READ_ONLY = TokenScope.of(permissions={"contents": "read"})


def _token(
    installation_id: int = 42,
    scope: TokenScope = UNRESTRICTED,
    value: str = "dummy-credential-a",
    expires_in: timedelta = timedelta(hours=1),
) -> InstallationToken:
    return InstallationToken(
        installation_id=installation_id,
        scope=scope,
        token=SecretStr(value),
        expires_at=NOW + expires_in,
    )


@pytest.fixture
def cache(redis_client: Redis) -> InstallationTokenCache:
    return InstallationTokenCache(redis_client)


async def test_miss_then_hit(cache: InstallationTokenCache) -> None:
    assert await cache.get(42, UNRESTRICTED, NOW) is None

    assert await cache.set(_token(), NOW, 0) is True
    cached = await cache.get(42, UNRESTRICTED, NOW)

    assert cached == _token()
    assert cached is not None
    assert cached.token.get_secret_value() == "dummy-credential-a"


async def test_entry_expires_in_redis_before_the_token_does(
    cache: InstallationTokenCache, redis_client: Redis
) -> None:
    await cache.set(_token(expires_in=timedelta(hours=1)), NOW, 0)

    ttl = await redis_client.ttl(cache_key(42, UNRESTRICTED))

    # One hour minus the five-minute margin, give or take the test's runtime.
    expected = int((timedelta(hours=1) - REFRESH_MARGIN).total_seconds())
    assert expected - 5 <= ttl <= expected


async def test_token_too_close_to_expiry_is_not_stored(
    cache: InstallationTokenCache, redis_client: Redis
) -> None:
    stored = await cache.set(_token(expires_in=REFRESH_MARGIN), NOW, 0)

    assert stored is False
    assert await redis_client.dbsize() == 0


async def test_cached_token_is_not_returned_inside_the_margin(
    cache: InstallationTokenCache,
) -> None:
    await cache.set(_token(expires_in=timedelta(hours=1)), NOW, 0)

    just_before = NOW + timedelta(hours=1) - REFRESH_MARGIN - timedelta(seconds=1)
    at_margin = NOW + timedelta(hours=1) - REFRESH_MARGIN

    assert await cache.get(42, UNRESTRICTED, just_before) is not None
    assert await cache.get(42, UNRESTRICTED, at_margin) is None


async def test_scopes_never_share_an_entry(cache: InstallationTokenCache) -> None:
    await cache.set(_token(scope=UNRESTRICTED, value="dummy-credential-all"), NOW, 0)

    # A narrower token must not be answered with the wide one, or vice versa.
    assert await cache.get(42, ONE_REPO, NOW) is None
    assert await cache.get(42, READ_ONLY, NOW) is None

    await cache.set(_token(scope=ONE_REPO, value="dummy-credential-repo"), NOW, 0)
    await cache.set(_token(scope=READ_ONLY, value="dummy-credential-read"), NOW, 0)

    scopes = {"all": UNRESTRICTED, "repo": ONE_REPO, "read": READ_ONLY}
    values = {name: await cache.get(42, scope, NOW) for name, scope in scopes.items()}
    assert {
        name: token.token.get_secret_value() if token else None
        for name, token in values.items()
    } == {
        "all": "dummy-credential-all",
        "repo": "dummy-credential-repo",
        "read": "dummy-credential-read",
    }


async def test_installations_never_share_an_entry(
    cache: InstallationTokenCache,
) -> None:
    await cache.set(_token(installation_id=42), NOW, 0)

    assert await cache.get(43, UNRESTRICTED, NOW) is None
    assert await cache.get(4, UNRESTRICTED, NOW) is None


async def test_entry_stored_under_the_wrong_key_is_discarded(
    cache: InstallationTokenCache, redis_client: Redis
) -> None:
    # Simulate the worst case: an entry for a WIDE token sits under the key
    # of a NARROW scope (a bug, a manual edit, a hash collision).
    wide = _token(scope=UNRESTRICTED, value="dummy-credential-wide")
    await cache.set(wide, NOW, 0)
    raw = await redis_client.get(cache_key(42, UNRESTRICTED))
    assert raw is not None
    await redis_client.set(cache_key(42, ONE_REPO), raw, ex=600)

    assert await cache.get(42, ONE_REPO, NOW) is None
    # And the bad entry is gone, not left for the next caller.
    assert await redis_client.exists(cache_key(42, ONE_REPO)) == 0


async def test_entry_of_another_installation_under_this_key_is_discarded(
    cache: InstallationTokenCache, redis_client: Redis
) -> None:
    await cache.set(_token(installation_id=43), NOW, 0)
    raw = await redis_client.get(cache_key(43, UNRESTRICTED))
    assert raw is not None
    await redis_client.set(cache_key(42, UNRESTRICTED), raw, ex=600)

    assert await cache.get(42, UNRESTRICTED, NOW) is None


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        "{}",
        json.dumps({"installation_id": 42, "scope": {}, "token": "x"}),
        json.dumps(
            {
                "installation_id": "42",
                "scope": {"repository_ids": None, "permissions": None},
                "token": "x",
                "expires_at": "2026-12-23T13:00:00+00:00",
            }
        ),
        json.dumps(
            {
                "installation_id": 42,
                "scope": {"repository_ids": None, "permissions": None},
                "token": "",
                "expires_at": "2026-12-23T13:00:00+00:00",
            }
        ),
        json.dumps(
            {
                "installation_id": 42,
                "scope": {"repository_ids": None, "permissions": None},
                "token": "x",
                "expires_at": "2026-12-23T13:00:00",
            }
        ),
        json.dumps(
            {
                "installation_id": 42,
                "scope": {"repository_ids": None, "permissions": ["contents"]},
                "token": "x",
                "expires_at": "2026-12-23T13:00:00+00:00",
            }
        ),
    ],
)
async def test_corrupt_entry_is_a_miss_and_is_deleted(
    cache: InstallationTokenCache, redis_client: Redis, raw: str
) -> None:
    key = cache_key(42, UNRESTRICTED)
    await redis_client.set(key, raw, ex=600)

    assert await cache.get(42, UNRESTRICTED, NOW) is None
    assert await redis_client.exists(key) == 0


async def test_delete_installation_removes_all_its_scopes_and_nothing_else(
    cache: InstallationTokenCache, redis_client: Redis
) -> None:
    for scope in (UNRESTRICTED, ONE_REPO, READ_ONLY):
        await cache.set(_token(installation_id=42, scope=scope), NOW, 0)
    await cache.set(_token(installation_id=4), NOW, 0)
    await cache.set(_token(installation_id=420), NOW, 0)
    await redis_client.set("codesage:something:else", "keep")

    deleted = await cache.delete_installation(42)

    assert deleted == 3
    for scope in (UNRESTRICTED, ONE_REPO, READ_ONLY):
        assert await cache.get(42, scope, NOW) is None
    # Installations 4 and 420 share digits with 42, not entries.
    assert await cache.get(4, UNRESTRICTED, NOW) is not None
    assert await cache.get(420, UNRESTRICTED, NOW) is not None
    assert await redis_client.get("codesage:something:else") == "keep"
    assert await cache.delete_installation(42) == 0


async def test_every_key_carries_the_prefix_and_a_ttl(
    cache: InstallationTokenCache, redis_client: Redis
) -> None:
    await cache.set(_token(scope=ONE_REPO), NOW, 0)

    keys = [key async for key in redis_client.scan_iter()]

    assert len(keys) == 1
    assert keys[0].startswith(f"{KEY_PREFIX}:42:")
    # -1 would mean "no expiry": a token that stays in Redis forever.
    assert await redis_client.ttl(keys[0]) > 0


# --- Invalidation epoch: a token requested before an invalidation -----------


async def test_epoch_starts_at_zero_and_moves_with_every_invalidation(
    cache: InstallationTokenCache, redis_client: Redis
) -> None:
    assert await cache.epoch(42) == 0

    await cache.delete_installation(42)
    await cache.delete_installation(42)

    assert await cache.epoch(42) == 2
    # Per installation: 43 and 4 are not affected.
    assert await cache.epoch(43) == 0
    assert await cache.epoch(4) == 0
    # The counter cleans itself up, long after any token of that time.
    ttl = await redis_client.ttl(epoch_key(42))
    assert 0 < ttl <= int(EPOCH_TTL.total_seconds())
    assert timedelta(hours=1) < EPOCH_TTL


async def test_token_requested_before_an_invalidation_is_not_stored(
    cache: InstallationTokenCache, redis_client: Redis
) -> None:
    # The race: a caller asks GitHub for a token, and while the answer is
    # on its way a webhook says the installation's tokens are outdated.
    seen = await cache.epoch(42)
    await cache.delete_installation(42)

    stored = await cache.set(_token(), NOW, seen)

    assert stored is False
    assert await cache.get(42, UNRESTRICTED, NOW) is None
    assert await redis_client.keys(f"{KEY_PREFIX}:*") == []


async def test_token_requested_after_the_invalidation_is_stored(
    cache: InstallationTokenCache,
) -> None:
    await cache.delete_installation(42)

    stored = await cache.set(_token(), NOW, await cache.epoch(42))

    assert stored is True
    assert await cache.get(42, UNRESTRICTED, NOW) is not None


async def test_invalidation_of_one_installation_does_not_block_another(
    cache: InstallationTokenCache,
) -> None:
    seen = await cache.epoch(43)
    await cache.delete_installation(42)

    assert await cache.set(_token(installation_id=43), NOW, seen) is True


async def test_invalidation_that_lands_between_two_stores_wins_over_both(
    cache: InstallationTokenCache, redis_client: Redis
) -> None:
    # Many callers and one invalidation at the same moment, many times. In
    # whatever order Redis runs them: after the invalidation nothing that
    # was requested before it is in the cache.
    for _ in range(20):
        await redis_client.flushdb()
        seen = await cache.epoch(42)
        await asyncio.gather(
            cache.set(_token(scope=UNRESTRICTED), NOW, seen),
            cache.set(_token(scope=ONE_REPO), NOW, seen),
            cache.delete_installation(42),
            cache.set(_token(scope=READ_ONLY), NOW, seen),
        )

        assert await redis_client.keys(f"{KEY_PREFIX}:*") == []


async def test_unreadable_epoch_stores_nothing(
    cache: InstallationTokenCache, redis_client: Redis
) -> None:
    await redis_client.set(epoch_key(42), "not-a-number")

    seen = await cache.epoch(42)

    # No caller can match it, so nothing is cached until it is rewritten.
    assert seen == -1
    assert await cache.set(_token(), NOW, seen) is False
    assert await cache.set(_token(), NOW, 0) is False


async def test_epoch_keys_are_separate_from_token_entries(
    cache: InstallationTokenCache, redis_client: Redis
) -> None:
    await cache.set(_token(), NOW, 0)
    await cache.delete_installation(42)

    # The scan for an installation's tokens does not match its counter,
    # and the counter holds a number, never a credential.
    assert not EPOCH_PREFIX.startswith(KEY_PREFIX)
    assert await redis_client.get(epoch_key(42)) == "1"
    assert await redis_client.keys(f"{KEY_PREFIX}:*") == []


async def test_cache_works_through_a_client_that_returns_bytes(
    redis_client: Redis,
) -> None:
    # The worker's Redis connection belongs to the queue library and
    # returns bytes where the API's client returns text.
    raw_client = Redis(
        **{
            **redis_client.connection_pool.connection_kwargs,
            "decode_responses": False,
        }
    )
    try:
        cache = InstallationTokenCache(raw_client)
        assert await cache.epoch(42) == 0
        assert await cache.set(_token(), NOW, 0) is True
        assert await cache.get(42, UNRESTRICTED, NOW) is not None

        assert await cache.delete_installation(42) == 1

        assert await cache.epoch(42) == 1
        assert await cache.get(42, UNRESTRICTED, NOW) is None
        assert await cache.set(_token(), NOW, 0) is False
    finally:
        await raw_client.aclose()
