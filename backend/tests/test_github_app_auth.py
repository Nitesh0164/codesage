"""The whole flow: cache -> App JWT -> GitHub (mocked) -> cache.

GitHub is mocked with respx. Redis is the real throwaway test Redis, so the
expiry and the key layout are tested against the real thing.
"""

import io
from datetime import datetime, timedelta

import httpx
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric import rsa
from redis.asyncio import Redis

from app.core.clock import utc_now
from app.core.logging import configure_logging
from app.github.app_auth import GitHubAppAuth
from app.github.app_key import AppPrivateKey
from app.github.client import GitHubAppClient
from app.github.errors import GitHubUnavailableError, InstallationNotFoundError
from app.github.token_cache import REFRESH_MARGIN, InstallationTokenCache, cache_key
from app.github.tokens import UNRESTRICTED, TokenScope
from support.github import (
    CLIENT_ID,
    DUMMY_TOKEN,
    NOW,
    mock_token,
    sent_jwt,
    token_answer,
    token_url,
    verified_claims,
)

HOUR = timedelta(hours=1)


class FakeClock:
    """A clock the test moves by hand."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def auth(
    app_private_key: AppPrivateKey, redis_client: Redis, clock: FakeClock
) -> GitHubAppAuth:
    return GitHubAppAuth(
        client_id=CLIENT_ID,
        private_key=app_private_key,
        cache=InstallationTokenCache(redis_client),
        client=GitHubAppClient(),
        clock=clock,
    )


async def test_first_call_asks_github_and_second_call_uses_the_cache(
    auth: GitHubAppAuth,
    http_mock: respx.MockRouter,
    rsa_private_key: rsa.RSAPrivateKey,
) -> None:
    route = mock_token(http_mock, installation_id=42)

    first = await auth.get_installation_token(42)
    second = await auth.get_installation_token(42)

    assert route.call_count == 1
    assert first == second
    assert first.token.get_secret_value() == DUMMY_TOKEN
    # The request was authenticated with a JWT signed by our key.
    claims = verified_claims(sent_jwt(route.calls.last.request), rsa_private_key)
    assert claims["iss"] == CLIENT_ID
    assert claims["exp"] - claims["iat"] == 10 * 60


async def test_token_is_renewed_shortly_before_it_expires(
    auth: GitHubAppAuth, http_mock: respx.MockRouter, clock: FakeClock
) -> None:
    route = http_mock.post(token_url(42))
    route.side_effect = [
        httpx.Response(201, json=token_answer("dummy-credential-old")),
        httpx.Response(201, json=token_answer("dummy-credential-new", 2 * HOUR)),
    ]

    old = await auth.get_installation_token(42)
    # One second inside the safety margin: the old token would still work at
    # GitHub, but a job starting now might outlive it.
    clock.advance(timedelta(hours=1) - REFRESH_MARGIN + timedelta(seconds=1))
    new = await auth.get_installation_token(42)

    assert route.call_count == 2
    assert old.token.get_secret_value() == "dummy-credential-old"
    assert new.token.get_secret_value() == "dummy-credential-new"


async def test_each_scope_gets_its_own_token_and_its_own_request(
    auth: GitHubAppAuth, http_mock: respx.MockRouter, redis_client: Redis
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        # A different credential per request body, like GitHub would issue.
        label = "all" if not request.content else "narrow"
        return httpx.Response(
            201,
            json={
                "token": f"dummy-credential-{label}",
                "expires_at": "2026-12-23T13:00:00Z",
            },
        )

    route = http_mock.post(token_url(42)).mock(side_effect=answer)
    narrow = TokenScope.of(repository_ids=[7], permissions={"contents": "read"})

    wide_token = await auth.get_installation_token(42)
    narrow_token = await auth.get_installation_token(42, narrow)
    # Asked again: both come from the cache, each from its own entry.
    wide_again = await auth.get_installation_token(42)
    narrow_again = await auth.get_installation_token(42, narrow)

    assert route.call_count == 2
    assert wide_token.token.get_secret_value() == "dummy-credential-all"
    assert narrow_token.token.get_secret_value() == "dummy-credential-narrow"
    assert wide_again == wide_token
    assert narrow_again == narrow_token
    assert narrow_again.scope == narrow
    assert await redis_client.exists(cache_key(42, UNRESTRICTED)) == 1
    assert await redis_client.exists(cache_key(42, narrow)) == 1
    assert await redis_client.dbsize() == 2


async def test_installations_do_not_share_tokens(
    auth: GitHubAppAuth, http_mock: respx.MockRouter
) -> None:
    first_route = mock_token(http_mock, 42, value="dummy-credential-42")
    second_route = mock_token(http_mock, 43, value="dummy-credential-43")

    first = await auth.get_installation_token(42)
    second = await auth.get_installation_token(43)

    assert (first_route.call_count, second_route.call_count) == (1, 1)
    assert first.token.get_secret_value() == "dummy-credential-42"
    assert second.token.get_secret_value() == "dummy-credential-43"


async def test_invalidate_forces_a_new_token_for_every_scope(
    auth: GitHubAppAuth, http_mock: respx.MockRouter
) -> None:
    route = mock_token(http_mock, installation_id=42)
    other = mock_token(http_mock, installation_id=43)
    narrow = TokenScope.of(repository_ids=[7])
    await auth.get_installation_token(42)
    await auth.get_installation_token(42, narrow)
    await auth.get_installation_token(43)

    deleted = await auth.invalidate_installation(42)
    await auth.get_installation_token(42)
    await auth.get_installation_token(42, narrow)
    await auth.get_installation_token(43)

    assert deleted == 2
    assert route.call_count == 4
    # Installation 43 was not touched.
    assert other.call_count == 1


async def test_failed_exchange_caches_nothing(
    auth: GitHubAppAuth, http_mock: respx.MockRouter, redis_client: Redis
) -> None:
    route = http_mock.post(token_url(42)).mock(return_value=httpx.Response(404))

    with pytest.raises(InstallationNotFoundError):
        await auth.get_installation_token(42)
    with pytest.raises(InstallationNotFoundError):
        await auth.get_installation_token(42)

    # No negative caching: the next call asks again.
    assert route.call_count == 2
    assert await redis_client.dbsize() == 0


async def test_short_lived_token_is_returned_but_not_cached(
    auth: GitHubAppAuth, http_mock: respx.MockRouter, redis_client: Redis
) -> None:
    route = mock_token(http_mock, expires_in=timedelta(minutes=3))

    token = await auth.get_installation_token(42)
    await auth.get_installation_token(42)

    assert token.token.get_secret_value() == DUMMY_TOKEN
    assert route.call_count == 2
    assert await redis_client.dbsize() == 0


@pytest.mark.parametrize("installation_id", [0, -1, True, "42", 4.2])
async def test_invalid_installation_id_is_refused_before_any_request(
    auth: GitHubAppAuth, http_mock: respx.MockRouter, installation_id: object
) -> None:
    route = mock_token(http_mock)

    with pytest.raises(ValueError, match="positive integer"):
        await auth.get_installation_token(installation_id)  # type: ignore[arg-type]

    assert route.call_count == 0


async def test_a_fresh_jwt_is_signed_for_every_exchange(
    auth: GitHubAppAuth, http_mock: respx.MockRouter, clock: FakeClock
) -> None:
    first_route = mock_token(http_mock, installation_id=42)
    second_route = mock_token(http_mock, installation_id=43)

    await auth.get_installation_token(42)
    clock.advance(timedelta(minutes=30))
    await auth.get_installation_token(43)

    # The JWT is never stored or reused: 30 minutes later a stored one would
    # be long expired.
    assert sent_jwt(first_route.calls.last.request) != sent_jwt(
        second_route.calls.last.request
    )


async def test_redis_failure_is_not_hidden(
    app_private_key: AppPrivateKey, http_mock: respx.MockRouter
) -> None:
    class BrokenRedis:
        def get(self, key: str) -> None:
            raise ConnectionError("redis is down")

    route = mock_token(http_mock)
    auth = GitHubAppAuth(
        client_id=CLIENT_ID,
        private_key=app_private_key,
        cache=InstallationTokenCache(BrokenRedis()),  # type: ignore[arg-type]
        client=GitHubAppClient(),
        clock=FakeClock(),
    )

    # Without the cache every job would request a new token and run into
    # GitHub's rate limit, so the failure is reported instead of worked around.
    with pytest.raises(ConnectionError):
        await auth.get_installation_token(42)
    assert route.call_count == 0


# --- Nothing secret is logged or stored in the clear ---------------------------


async def test_logs_contain_ids_and_durations_but_no_credential(
    auth: GitHubAppAuth,
    http_mock: respx.MockRouter,
    redis_client: Redis,
    rsa_private_key_pem: bytes,
) -> None:
    buffer = io.StringIO()
    configure_logging("DEBUG", "json", stream=buffer)
    route = mock_token(http_mock, installation_id=42)
    http_mock.post(token_url(43)).mock(
        return_value=httpx.Response(500, json={"message": DUMMY_TOKEN})
    )
    narrow = TokenScope.of(repository_ids=[987654321])

    await auth.get_installation_token(42)
    await auth.get_installation_token(42)
    await auth.get_installation_token(42, narrow)
    with pytest.raises(GitHubUnavailableError):
        await auth.get_installation_token(43)
    await redis_client.set(cache_key(42, UNRESTRICTED), "corrupt", ex=60)
    await auth.get_installation_token(42)
    await auth.invalidate_installation(42)

    logged = buffer.getvalue()
    for event in (
        "installation_token_issued",
        "installation_token_cache_hit",
        "installation_token_cache_entry_discarded",
        "installation_tokens_invalidated",
    ):
        assert event in logged
    assert '"installation_id": 42' in logged
    assert '"expires_in_seconds": 3600' in logged
    # Not the token, not a JWT, not the key, not the Authorization header,
    # not even which repositories a token was narrowed to.
    assert DUMMY_TOKEN not in logged
    for call in route.calls:
        assert sent_jwt(call.request) not in logged
    assert "eyJ" not in logged
    assert "Bearer" not in logged
    assert "PRIVATE KEY" not in logged
    assert rsa_private_key_pem.decode()[40:80] not in logged
    assert "987654321" not in logged


def test_default_clock_is_timezone_aware_utc() -> None:
    assert utc_now().utcoffset() == timedelta(0)


async def test_token_issued_while_the_installation_is_invalidated_is_not_cached(
    auth: GitHubAppAuth, http_mock: respx.MockRouter, redis_client: Redis
) -> None:
    cache = InstallationTokenCache(redis_client)

    async def invalidated_meanwhile(request: httpx.Request) -> httpx.Response:
        # While GitHub answers, the webhook worker learns that the
        # installation changed and drops its cached tokens.
        await cache.delete_installation(42)
        return httpx.Response(201, json=token_answer("dummy-credential-outdated"))

    route = http_mock.post(token_url(42)).mock(side_effect=invalidated_meanwhile)

    token = await auth.get_installation_token(42)

    # The caller that asked gets its answer ...
    assert token.token.get_secret_value() == "dummy-credential-outdated"
    # ... but nobody else will: it was not cached.
    assert await redis_client.exists(cache_key(42, UNRESTRICTED)) == 0

    # The next caller asks GitHub again, and that token is cached.
    route.mock(return_value=httpx.Response(201, json=token_answer("dummy-new")))
    fresh = await auth.get_installation_token(42)
    again = await auth.get_installation_token(42)

    assert fresh.token.get_secret_value() == "dummy-new"
    assert again == fresh
    assert route.call_count == 2
