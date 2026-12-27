"""The one-time sign-in state, against the real (throwaway) test Redis."""

import asyncio
import hashlib
import json

import pytest
from redis.asyncio import Redis

from app.auth.state_store import (
    KEY_PREFIX,
    STATE_TTL,
    IssuedState,
    OAuthStateStore,
    PendingLogin,
    state_key,
)


@pytest.fixture
def store(redis_client: Redis) -> OAuthStateStore:
    return OAuthStateStore(redis_client)


# --- Issuing -------------------------------------------------------------------


async def test_issue_and_consume_returns_what_was_remembered(
    store: OAuthStateStore,
) -> None:
    issued = await store.issue("/repos/7")

    pending = await store.consume(issued.state, issued.browser_nonce)

    assert pending == PendingLogin(
        next_path="/repos/7", code_verifier=issued.code_verifier
    )


async def test_every_sign_in_gets_three_fresh_random_values(
    store: OAuthStateStore,
) -> None:
    many = [await store.issue("/") for _ in range(20)]
    values = [v for i in many for v in (i.state, i.browser_nonce, i.code_verifier)]

    # 256 random bits each, and no value doubles as another.
    assert len(set(values)) == 60
    assert all(len(value) == 43 for value in values)


async def test_entry_expires_by_itself(
    store: OAuthStateStore, redis_client: Redis
) -> None:
    issued = await store.issue("/")

    ttl = await redis_client.ttl(state_key(issued.state))

    # -1 would mean "never expires".
    assert 0 < ttl <= int(STATE_TTL.total_seconds())
    assert STATE_TTL.total_seconds() == 600


async def test_expired_state_is_refused(
    store: OAuthStateStore, redis_client: Redis
) -> None:
    issued = await store.issue("/")
    # One millisecond instead of ten minutes, then wait for Redis to act.
    await redis_client.pexpire(state_key(issued.state), 1)
    await asyncio.sleep(0.05)

    assert await store.consume(issued.state, issued.browser_nonce) is None


async def test_redis_holds_hashes_not_usable_values(
    store: OAuthStateStore, redis_client: Redis
) -> None:
    issued = await store.issue("/repos")

    keys = await redis_client.keys("*")
    entry = await redis_client.get(keys[0])

    state_hash = hashlib.sha256(issued.state.encode()).hexdigest()
    assert keys == [f"{KEY_PREFIX}:{state_hash}"]
    # Neither the state nor the cookie value can be read out of Redis.
    assert issued.state not in keys[0] + entry
    assert issued.browser_nonce not in entry
    assert json.loads(entry) == {
        "next": "/repos",
        "code_verifier": issued.code_verifier,
        "nonce_sha256": hashlib.sha256(issued.browser_nonce.encode()).hexdigest(),
    }


def test_values_do_not_show_up_when_printed() -> None:
    issued = IssuedState(state="s" * 43, browser_nonce="n" * 43, code_verifier="v" * 43)
    pending = PendingLogin(next_path="/", code_verifier="v" * 43)

    for text in (repr(issued), str(issued), f"{issued}", repr(pending), str(pending)):
        assert "sss" not in text
        assert "nnn" not in text
        assert "vvv" not in text


# --- Single use ----------------------------------------------------------------


async def test_state_works_exactly_once(
    store: OAuthStateStore, redis_client: Redis
) -> None:
    issued = await store.issue("/")

    first = await store.consume(issued.state, issued.browser_nonce)
    second = await store.consume(issued.state, issued.browser_nonce)

    assert first is not None
    assert second is None
    assert await redis_client.keys("*") == []


async def test_of_many_callbacks_at_once_exactly_one_wins(
    store: OAuthStateStore,
) -> None:
    for _ in range(10):
        issued = await store.issue("/")

        results = await asyncio.gather(
            *(store.consume(issued.state, issued.browser_nonce) for _ in range(8))
        )

        assert sum(result is not None for result in results) == 1


async def test_wrong_browser_is_refused_and_uses_the_state_up(
    store: OAuthStateStore, redis_client: Redis
) -> None:
    victim = await store.issue("/")
    attacker = await store.issue("/")

    # The attacker's state arrives with the victim's cookie (login CSRF).
    assert await store.consume(attacker.state, victim.browser_nonce) is None

    # The state was seen, so it is gone, also for its rightful browser.
    assert await store.consume(attacker.state, attacker.browser_nonce) is None
    assert await redis_client.exists(state_key(attacker.state)) == 0
    # The victim's own sign-in is untouched.
    assert await store.consume(victim.state, victim.browser_nonce) is not None


@pytest.mark.parametrize("nonce", [None, "", "short", "n" * 44, "n" * 42 + "!"])
async def test_missing_or_malformed_cookie_is_refused_and_uses_the_state_up(
    store: OAuthStateStore, redis_client: Redis, nonce: str | None
) -> None:
    issued = await store.issue("/")

    assert await store.consume(issued.state, nonce) is None
    assert await redis_client.exists(state_key(issued.state)) == 0


async def test_unknown_state_is_refused(store: OAuthStateStore) -> None:
    issued = await store.issue("/")

    assert await store.consume("x" * 43, issued.browser_nonce) is None
    # The real one still works afterwards.
    assert await store.consume(issued.state, issued.browser_nonce) is not None


@pytest.mark.parametrize(
    "state",
    [None, "", "short", "s" * 42, "s" * 44, "s" * 42 + "*", "s" * 42 + "\n", "é" * 43],
)
async def test_malformed_state_never_reaches_redis(state: str | None) -> None:
    class NoRedis:
        def __getattr__(self, name: str) -> object:
            raise AssertionError("a malformed state must not cause a Redis call")

    store = OAuthStateStore(NoRedis())  # type: ignore[arg-type]

    assert await store.consume(state, "n" * 43) is None


@pytest.mark.parametrize(
    "entry",
    [
        "not json",
        "[]",
        '"text"',
        "{}",
        '{"next": "/", "code_verifier": "v"}',
        '{"next": "/", "code_verifier": 5, "nonce_sha256": "x"}',
    ],
)
async def test_unreadable_entry_is_refused_and_removed(
    store: OAuthStateStore, redis_client: Redis, entry: str
) -> None:
    state = "s" * 43
    await redis_client.set(state_key(state), entry)

    assert await store.consume(state, "n" * 43) is None
    assert await redis_client.exists(state_key(state)) == 0


async def test_existing_entry_is_never_overwritten(
    store: OAuthStateStore,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Force the "impossible" clash: the same state twice.
    monkeypatch.setattr(
        "app.auth.state_store.secrets.token_urlsafe", lambda n: "a" * 43
    )
    await store.issue("/first")
    await store.issue("/second")

    entry = json.loads(await redis_client.get(state_key("a" * 43)))

    assert entry["next"] == "/first"


async def test_store_works_through_a_client_that_returns_bytes(
    redis_client: Redis,
) -> None:
    raw_client = Redis(
        **{
            **redis_client.connection_pool.connection_kwargs,
            "decode_responses": False,
        }
    )
    try:
        store = OAuthStateStore(raw_client)
        issued = await store.issue("/repos")

        pending = await store.consume(issued.state, issued.browser_nonce)

        assert pending is not None
        assert pending.next_path == "/repos"
    finally:
        await raw_client.aclose()
