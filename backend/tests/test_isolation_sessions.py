"""Sessions: one cookie, one person. Never two, never a mixture.

Session swapping in every form this suite could think of: somebody else's
CSRF token, two session cookies at once, a damaged or borrowed token, a
token offered anywhere but in the cookie, one browser that changes hands,
and a sign-in in a browser that still holds another person's session.

The sessions are real rows in the test database, created by the real
sign-in code and looked up by the real session service.
"""

import hashlib
from itertools import permutations

import httpx
import pytest
import respx
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import text

from app.auth.session_tokens import csrf_token_for
from app.auth.state_store import OAuthStateStore
from app.github.oauth import GitHubOAuthClient
from app.services.login import GitHubLoginService
from support.accounts import recorder
from support.isolation import (
    ADMIN_REPOSITORIES,
    BOB,
    COOKIE,
    CSRF,
    LOGOUT,
    ME,
    PEOPLE,
    REPOS_PATH,
    VISITOR,
    World,
)
from support.oauth import (
    BASE_URL,
    CLIENT_ID,
    DUMMY_CLIENT_SECRET,
    DUMMY_CODE,
    mock_exchange,
    mock_user,
    query_of,
    user_answer,
)

LOGIN = "/auth/github/login"
CALLBACK = "/auth/github/callback"


def _cookie(*tokens: str) -> dict[str, str]:
    """A Cookie header with these session values, in this order."""
    return {"Cookie": "; ".join(f"{COOKIE}={token}" for token in tokens)}


async def _who(world: World, headers: dict[str, str]) -> str | None:
    """Whose answer does a request with these headers get? ``None`` = 401."""
    answer = await world.call(VISITOR, "GET", ME, headers=headers)
    if answer.status_code == 401:
        return None
    assert answer.status_code == 200
    login = answer.json()["user"]["login"]
    (person,) = [key for key, who in PEOPLE.items() if who.login == login]
    return person


async def _active_sessions(world: World) -> dict[str, int]:
    """person -> how many of their sessions have not been ended."""
    async with world.factory() as session:
        rows = await session.execute(
            text(
                "SELECT user_id, count(*) FROM sessions "
                "WHERE revoked_at IS NULL GROUP BY user_id"
            )
        )
        counts = dict(tuple(row) for row in rows)
    return {person: counts.get(world.user_ids[person], 0) for person in PEOPLE}


# --- One cookie, one person ---------------------------------------------------------


async def test_each_cookie_is_its_owner(world: World) -> None:
    for person in PEOPLE:
        assert await _who(world, world.cookie(person)) == person
    assert await _who(world, {}) is None


async def test_one_browser_that_changes_hands_changes_person_at_once(
    world: World,
) -> None:
    # The same connection, alternating cookies: nothing about the person
    # before sticks to the next request.
    for person in ("alice", "bob", "alice", "dana", "carol", "bob", "alice"):
        listed = await world.call(person, "GET", REPOS_PATH)
        admin = await world.call(person, "GET", ADMIN_REPOSITORIES)

        assert await _who(world, world.cookie(person)) == person
        assert listed.json()["repositories"] == world.listing(person)
        assert admin.status_code == (200 if person == "dana" else 404)
    assert await _who(world, {}) is None


# --- Somebody else's CSRF token -------------------------------------------------------


async def test_my_cookie_with_another_users_csrf_token_changes_nothing(
    world: World,
) -> None:
    before = await _active_sessions(world)

    for owner in ("bob", "carol", "dana"):
        answer = await world.call(
            "alice", "POST", LOGOUT, headers={CSRF: world.csrf(owner)}
        )
        assert answer.status_code == 403, owner

    assert await _active_sessions(world) == before
    assert await world.problems() == []


async def test_a_csrf_token_without_its_session_signs_nobody_out(world: World) -> None:
    # A visitor who somehow knows alice's CSRF token, but has no cookie.
    answer = await world.call(
        VISITOR, "POST", LOGOUT, headers={CSRF: world.csrf("alice")}
    )

    assert answer.status_code == 204
    assert "set-cookie" not in answer.headers
    assert await world.problems() == []


async def test_a_csrf_token_is_no_session(world: World) -> None:
    for person in PEOPLE:
        assert await _who(world, _cookie(world.csrf(person))) is None


# --- Two cookies at once --------------------------------------------------------------


@pytest.mark.parametrize(("first", "second"), list(permutations(["alice", "bob"], 2)))
async def test_two_session_cookies_are_one_person_and_never_a_mixture(
    world: World, first: str, second: str
) -> None:
    both = _cookie(world.tokens[first], world.tokens[second])

    # The server reads the value that comes last. Which one it reads
    # matters less than this: every answer is about that ONE person.
    who = await _who(world, both)
    assert who == second

    listed = await world.call(VISITOR, "GET", REPOS_PATH, headers=both)
    assert listed.json()["repositories"] == world.listing(who)
    for person in (first, second):
        own_repo = "A1" if person == "alice" else "B1"
        answer = await world.call(
            VISITOR, "GET", world.repo_path(own_repo), headers=both
        )
        assert answer.status_code == (200 if person == who else 404)

    # A changing request needs the CSRF token of that same session.
    other = first
    refused = await world.call(
        VISITOR, "POST", LOGOUT, headers={**both, CSRF: world.csrf(other)}
    )
    assert refused.status_code == 403
    assert await world.problems() == []


async def test_a_valid_cookie_next_to_a_worthless_one(world: World) -> None:
    junk = "x" * 43
    alice = world.tokens["alice"]

    # Whichever value is read, the answer is alice's or nobody's.
    assert await _who(world, _cookie(alice, junk)) in ("alice", None)
    assert await _who(world, _cookie(junk, alice)) in ("alice", None)
    assert await _who(world, _cookie(junk, junk)) is None


# --- Damaged and borrowed tokens ------------------------------------------------------


def _damaged(alice: str, bob: str) -> dict[str, str]:
    half = len(bob) // 2
    last = "A" if bob[-1] != "A" else "B"
    return {
        "last character changed": bob[:-1] + last,
        "first character changed": ("A" if bob[0] != "A" else "B") + bob[1:],
        "upper case": bob.upper(),
        "lower case": bob.lower(),
        "shortened": bob[:-1],
        "lengthened": bob + "A",
        "twice": bob + bob,
        "two halves of two people": alice[:half] + bob[half:],
        "its SHA-256": hashlib.sha256(bob.encode()).hexdigest(),
        "quoted": f'"{bob}x"',
        "empty": "",
    }


async def test_a_damaged_or_assembled_token_is_nobody(world: World) -> None:
    before = await world.snapshot("sessions")
    alice, bob = world.tokens["alice"], world.tokens["bob"]

    for what, token in _damaged(alice, bob).items():
        if token in (alice, bob):
            continue
        assert await _who(world, _cookie(token)) is None, what

    assert await world.snapshot("sessions") == before


async def test_a_session_is_accepted_from_the_cookie_and_from_nowhere_else(
    world: World,
) -> None:
    token = world.tokens["bob"]
    offers: tuple[dict[str, dict[str, str]], ...] = (
        {"headers": {"Authorization": f"Bearer {token}"}},
        {"headers": {"Authorization": token}},
        {"headers": {"X-Session-Token": token, "X-Auth-Token": token}},
        {"headers": {COOKIE: token}},
        {"params": {COOKIE: token, "session": token, "token": token}},
        {"headers": {"Cookie": f"session={token}; __Host-{COOKIE}={token}"}},
    )

    for offer in offers:
        answer = await world.call(VISITOR, "GET", ME, **offer)
        assert answer.status_code == 401, offer


# --- Signing out and being signed out -------------------------------------------------


async def test_signing_out_ends_that_one_session(world: World) -> None:
    first = world.tokens["alice"]
    second = await world.sign_in("alice")

    answer = await world.call(
        VISITOR, "POST", LOGOUT, headers={**_cookie(first), CSRF: csrf_token_for(first)}
    )

    assert answer.status_code == 204
    assert await _who(world, _cookie(first)) is None
    # Her other browser, and everybody else, are still signed in.
    assert await _who(world, _cookie(second)) == "alice"
    assert await _active_sessions(world) == {
        "alice": 1,
        "bob": 1,
        "carol": 1,
        "dana": 1,
    }
    assert await world.problems() == []


async def test_a_session_cannot_sign_out_another_session_of_the_same_person(
    world: World,
) -> None:
    first = world.tokens["alice"]
    second = await world.sign_in("alice")

    # The second browser presents the FIRST browser's CSRF token.
    answer = await world.call(
        VISITOR,
        "POST",
        LOGOUT,
        headers={**_cookie(second), CSRF: csrf_token_for(first)},
    )

    assert answer.status_code == 403
    assert await _who(world, _cookie(first)) == "alice"
    assert await _who(world, _cookie(second)) == "alice"


async def test_an_ended_session_never_comes_back(world: World) -> None:
    old = world.tokens["alice"]
    await world.sign_out("alice")
    assert await _who(world, _cookie(old)) is None

    new = await world.sign_in("alice")
    await world.sync("alice")

    assert new != old
    assert await _who(world, _cookie(old)) is None
    assert await _who(world, _cookie(new)) == "alice"
    assert await world.problems() == []


async def test_a_revocation_ends_every_session_of_one_person_only(world: World) -> None:
    first = world.tokens["alice"]
    second = await world.sign_in("alice")

    await world.revoke("alice")

    assert await _who(world, _cookie(first)) is None
    assert await _who(world, _cookie(second)) is None
    assert await _active_sessions(world) == {
        "alice": 0,
        "bob": 1,
        "carol": 1,
        "dana": 1,
    }
    assert await world.problems() == []


async def test_one_persons_many_sign_ins_end_only_their_own_oldest_sessions(
    world: World,
) -> None:
    oldest = world.tokens["alice"]

    # One person, at most ten sessions: the eleventh ends the oldest.
    for _ in range(10):
        await world.sign_in("alice")

    assert await _who(world, _cookie(oldest)) is None
    assert await _active_sessions(world) == {
        "alice": 10,
        "bob": 1,
        "carol": 1,
        "dana": 1,
    }
    assert await world.problems() == []


# --- A sign-in in a browser that holds another person's session -----------------------


@pytest.fixture
def sign_in_enabled(world: World, redis_client: Redis) -> None:
    """The real sign-in service on the world's app: real one-time state in
    the test Redis, the real database step. Only GitHub is mocked."""
    world.app.state.login_service = GitHubLoginService(
        client_id=CLIENT_ID,
        base_url=BASE_URL,
        callback_url=f"{BASE_URL}{CALLBACK}",
        states=OAuthStateStore(redis_client),
        oauth=GitHubOAuthClient(CLIENT_ID, SecretStr(DUMMY_CLIENT_SECRET)),
        complete=recorder(world.factory, world.clock),
        clock=world.clock,
    )


def _browser(world: World) -> httpx.AsyncClient:
    """A browser of its own: it keeps the cookies it is given."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=world.app), base_url=BASE_URL
    )


@pytest.mark.usefixtures("sign_in_enabled")
async def test_signing_in_as_somebody_else_in_my_browser(
    world: World, http_mock: respx.MockRouter
) -> None:
    mock_exchange(http_mock)
    mock_user(
        http_mock,
        user_answer(
            id=BOB.github_user_id,
            login=BOB.login,
            name=BOB.name,
            avatar_url=BOB.avatar_url,
        ),
    )
    alices = world.tokens["alice"]
    bobs_other_browser = world.tokens["bob"]

    async with _browser(world) as browser:
        # The browser is alice's. Then somebody signs in with GitHub in it,
        # and GitHub says: this is bob.
        browser.cookies.set(COOKIE, alices, domain="127.0.0.1")
        start = await browser.get(LOGIN)
        state = query_of(start.headers["location"])["state"]
        world.clock.advance(seconds=1)
        done = await browser.get(CALLBACK, params={"code": DUMMY_CODE, "state": state})
        assert done.status_code == 302
        new = browser.cookies[COOKIE]

        # From here on this browser is bob, completely.
        me = (await browser.get(ME)).json()
        assert me["user"]["login"] == BOB.login
        assert me["csrf_token"] == csrf_token_for(new)
        listed = (await browser.get(REPOS_PATH)).json()
        assert listed["repositories"] == world.listing("bob")
        assert (await browser.get(world.repo_path("A1"))).status_code == 404
        # alice's CSRF token proves nothing for bob's session.
        refused = await browser.post(LOGOUT, headers={CSRF: csrf_token_for(alices)})
        assert refused.status_code == 403

    assert new not in (alices, bobs_other_browser)
    # The session the browser had before is over; it was replaced.
    assert await _who(world, _cookie(alices)) is None
    # bob's own other browser is untouched.
    assert await _who(world, _cookie(bobs_other_browser)) == "bob"
    assert await _who(world, _cookie(new)) == "bob"
    world.model.sign_out("alice")
    world.old_tokens["bob"].append(new)
    assert await world.problems() == []


@pytest.mark.usefixtures("sign_in_enabled")
async def test_a_sign_in_started_in_one_browser_cannot_be_finished_in_another(
    world: World, http_mock: respx.MockRouter
) -> None:
    exchange = mock_exchange(http_mock)
    mock_user(http_mock, user_answer(id=BOB.github_user_id, login=BOB.login))

    async with _browser(world) as bobs, _browser(world) as alices:
        alices.cookies.set(COOKIE, world.tokens["alice"], domain="127.0.0.1")
        # bob starts a sign-in and gets alice's browser to open the link
        # GitHub would send HIM back to.
        start = await bobs.get(LOGIN)
        state = query_of(start.headers["location"])["state"]
        done = await alices.get(CALLBACK, params={"code": DUMMY_CODE, "state": state})

        # Refused before GitHub is asked anything: alice's browser does not
        # hold the cookie that belongs to this sign-in.
        assert done.status_code == 302
        assert exchange.call_count == 0
        assert alices.cookies[COOKIE] == world.tokens["alice"]
        assert (await alices.get(ME)).json()["user"]["login"] == PEOPLE["alice"].login

    assert await world.problems() == []
