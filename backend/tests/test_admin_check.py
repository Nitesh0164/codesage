"""The live admin check: what each kind of answer from GitHub turns into.

Real PostgreSQL (the user's stored token is read and, where needed,
refreshed the real way); GitHub is a stand-in that answers from a dict or
raises what the real client would raise.

The world of ``support.authz.two_tenants``:

    installation 4242: repositories 701, 702     installation 5151: 703
    ALICE: 701 admin, 702 read                   BOB: 703 write
"""

import io
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import text

from app.core.config import Settings
from app.core.logging import configure_logging
from app.github.errors import (
    GitHubAppError,
    GitHubUnavailableError,
    ListingTooLargeError,
    TokenRefreshRefusedError,
    UserRequestRefusedError,
    UserTokenRejectedError,
)
from app.github.user_api import RequestBudget
from app.repositories.consents import ConsentTarget
from app.services.admin_check import (
    AdminCheck,
    LiveAdminVerifier,
    Verdict,
    build_live_admin_verifier,
)
from app.services.sessions import SignedInUser
from app.services.user_tokens import UserTokenService
from support.access import (
    StubGitHub,
    access_rows,
    set_access_expiry,
    sign_in,
    user_row,
    vault,
)
from support.accounts import SessionFactory, all_credentials
from support.authz import (
    ALICE_GITHUB_ID,
    ALICE_LOGIN,
    BOB_GITHUB_ID,
    TwoTenants,
    two_tenants,
)
from support.consent import RoutedGitHub
from support.installations import (
    INSTALLATION_ID,
    OTHER_INSTALLATION_ID,
    REPO_A,
    REPO_B,
    REPO_C,
)
from support.keys import DUMMY_KEY, DUMMY_OTHER_KEY
from support.oauth import CLIENT_ID, DUMMY_CLIENT_SECRET

ALICE_TOKEN = f"dummy-test-only-access-of-{ALICE_GITHUB_ID}"
NEW_TOKEN = "dummy-test-only-new-access-0001"
REPO_A_IN_4242 = ConsentTarget(
    github_repository_id=REPO_A,
    github_installation_id=INSTALLATION_ID,
    has_open_consent=False,
)


async def _a_minute_later(factory: SessionFactory) -> TwoTenants:
    """The world, a minute after it was set up: whatever a test finds
    stamped with the present was written by the check, not by the setup."""
    tenants = await two_tenants(factory)
    tenants.world.clock.advance(minutes=1)
    return tenants


@pytest.fixture
async def t(session_factory: SessionFactory) -> TwoTenants:
    return await _a_minute_later(session_factory)


@pytest.fixture
async def live(committing_sessions: SessionFactory) -> TwoTenants:
    return await _a_minute_later(committing_sessions)


def _github(t: TwoTenants, user: SignedInUser | None = None) -> StubGitHub:
    """What GitHub says about this user."""
    return t.world.github[(user or t.alice).user_id]


async def _check(
    t: TwoTenants,
    user: SignedInUser | None = None,
    repository_id: int | None = None,
    target: ConsentTarget = REPO_A_IN_4242,
    **limits: Any,
) -> AdminCheck:
    return await t.world.verifier(**limits).verify(
        user or t.alice, repository_id or t.repo_a, target
    )


async def _sync_requested(t: TwoTenants, user: SignedInUser | None = None) -> bool:
    row = await user_row(t.world.factory, (user or t.alice).user_id)
    return row.access_sync_requested_at == t.world.clock()


async def _stored(t: TwoTenants) -> dict[tuple[int, int], str]:
    return await access_rows(t.world.factory)


# --- Yes ---------------------------------------------------------------------------


async def test_admin_on_github_is_a_yes_with_a_proof(t: TwoTenants) -> None:
    before = await _stored(t)

    check = await _check(t)

    assert (check.verdict, check.reason) == (Verdict.ADMIN, "admin")
    assert check.retry_after_seconds is None
    proof = check.proof
    assert proof is not None
    assert (
        proof.user_id,
        proof.github_repository_id,
        proof.github_installation_id,
        proof.asked_at,
    ) == (t.alice.user_id, REPO_A, INSTALLATION_ID, t.world.clock())
    # One question, with Alice's own token. Nothing stored was touched.
    github = _github(t)
    assert (github.finds, github.tokens_seen[-1]) == (1, ALICE_TOKEN)
    assert await _stored(t) == before
    assert not await _sync_requested(t)


async def test_the_proof_is_as_old_as_the_question_not_the_answer(
    t: TwoTenants,
) -> None:
    asked_at = t.world.clock()

    async def github_takes_its_time() -> None:
        t.world.clock.advance(seconds=9)

    _github(t).during_find = github_takes_its_time

    check = await _check(t)

    assert check.proof is not None
    assert check.proof.asked_at == asked_at
    assert t.world.clock() == asked_at + timedelta(seconds=9)


async def test_the_question_is_about_the_target_and_nothing_else(
    t: TwoTenants,
) -> None:
    # Alice administers 701, not 702. Asked about 702 the answer is no,
    # whatever she holds next door.
    about_b = ConsentTarget(REPO_B, INSTALLATION_ID, has_open_consent=False)

    assert (await _check(t, t.alice, t.repo_b, about_b)).verdict is Verdict.DENIED
    assert (await _check(t)).verdict is Verdict.ADMIN


async def test_a_check_cannot_contradict_itself(t: TwoTenants) -> None:
    proof = (await _check(t)).proof
    assert proof is not None

    # "Yes" without a proof, and a proof with anything but "yes".
    with pytest.raises(ValueError, match="a proof goes with the verdict admin"):
        AdminCheck(Verdict.ADMIN, "admin")
    for verdict in (Verdict.DENIED, Verdict.UNAVAILABLE, Verdict.UNVERIFIABLE):
        with pytest.raises(ValueError, match="a proof goes with the verdict admin"):
            AdminCheck(verdict, "github_unavailable", proof=proof)
        assert AdminCheck(verdict, "github_unavailable").proof is None


# --- No ----------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["maintain", "write", "triage", "read", None])
async def test_anything_below_admin_is_a_no(t: TwoTenants, role: str | None) -> None:
    # Stored: admin (the last sync). On GitHub, meanwhile: less.
    _github(t).installations[INSTALLATION_ID][REPO_A] = role

    check = await _check(t)

    assert (check.verdict, check.reason, check.proof) == (
        Verdict.DENIED,
        "not_admin",
        None,
    )


async def test_a_repository_github_does_not_list_is_a_no(t: TwoTenants) -> None:
    del _github(t).installations[INSTALLATION_ID][REPO_A]

    check = await _check(t)

    assert (check.verdict, check.reason, check.proof) == (
        Verdict.DENIED,
        "not_listed",
        None,
    )


@pytest.mark.parametrize("status", [403, 404])
async def test_an_installation_github_refuses_is_a_no(
    t: TwoTenants, status: int
) -> None:
    _github(t).fail_find = [UserRequestRefusedError(status)]

    check = await _check(t)

    assert (check.verdict, check.reason, check.proof) == (
        Verdict.DENIED,
        "installation_refused",
        None,
    )


async def test_somebody_from_another_tenant_gets_a_no(t: TwoTenants) -> None:
    # Bob asks about Alice's repository. GitHub does not even let him see
    # the installation.
    before = await _stored(t)

    check = await _check(t, t.bob)

    assert (check.verdict, check.reason) == (Verdict.DENIED, "installation_refused")
    # Bob's question went out with Bob's token, to Bob's GitHub.
    assert _github(t, t.bob).tokens_seen[-1] == (
        f"dummy-test-only-access-of-{BOB_GITHUB_ID}"
    )
    assert _github(t, t.alice).finds == 0
    # Nothing of Alice's was touched; Bob had no row there to lose.
    assert await _stored(t) == before
    assert await _sync_requested(t, t.bob)
    assert not await _sync_requested(t, t.alice)


async def test_githubs_no_removes_the_stored_row_and_asks_for_a_sync(
    t: TwoTenants,
) -> None:
    before = await _stored(t)
    assert before[(t.alice.user_id, REPO_A)] == "admin"
    _github(t).installations[INSTALLATION_ID][REPO_A] = "write"
    t.world.clock.advance(minutes=1)

    check = await _check(t)

    assert check.verdict is Verdict.DENIED
    # Exactly the row GitHub contradicted. Her other repository, and
    # everybody else's rows, stay.
    after = await _stored(t)
    assert (t.alice.user_id, REPO_A) not in after
    assert after == {k: v for k, v in before.items() if k != (t.alice.user_id, REPO_A)}
    assert (t.alice.user_id, REPO_B) in after
    assert (t.bob.user_id, REPO_C) in after
    # The next sync will write what GitHub says then.
    assert await _sync_requested(t, t.alice)
    assert not await _sync_requested(t, t.bob)


# --- Could not answer --------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        GitHubUnavailableError("timeout"),
        GitHubUnavailableError("network error"),
        GitHubUnavailableError("HTTP 502"),
        GitHubUnavailableError("HTTP 302"),
        GitHubUnavailableError("unexpected answer"),
        GitHubUnavailableError("unreadable answer"),
        GitHubUnavailableError("incomplete listing"),
    ],
    ids=lambda e: e.reason,
)
async def test_an_outage_is_neither_yes_nor_no(
    t: TwoTenants, error: GitHubUnavailableError
) -> None:
    before = await _stored(t)
    _github(t).fail_find = [error]

    check = await _check(t)

    assert (check.verdict, check.reason, check.proof, check.retry_after_seconds) == (
        Verdict.UNAVAILABLE,
        "github_unavailable",
        None,
        None,
    )
    # Nothing is known, so nothing is corrected.
    assert await _stored(t) == before
    assert not await _sync_requested(t)
    # Not retried within the check: the person is waiting.
    assert _github(t).finds == 1


@pytest.mark.parametrize("seconds", [77, 0, None])
async def test_a_rate_limit_is_an_outage_with_a_waiting_time(
    t: TwoTenants, seconds: int | None
) -> None:
    before = await _stored(t)
    _github(t).fail_find = [
        GitHubUnavailableError("rate limited", retry_after_seconds=seconds)
    ]

    check = await _check(t)

    assert (check.verdict, check.reason, check.proof, check.retry_after_seconds) == (
        Verdict.UNAVAILABLE,
        "github_rate_limited",
        None,
        seconds,
    )
    assert await _stored(t) == before


async def test_a_refresh_that_cannot_reach_github_is_an_outage(t: TwoTenants) -> None:
    # The token is about to expire and GitHub's token endpoint is down:
    # the question could not even be sent.
    await set_access_expiry(t.world.factory, t.alice.user_id, t.world.clock())
    t.world.oauth.fail = GitHubUnavailableError("timeout")

    check = await _check(t)

    assert (check.verdict, check.reason) == (Verdict.UNAVAILABLE, "github_unavailable")
    assert _github(t).finds == 0


# --- Could not be asked properly ----------------------------------------------------


async def test_a_listing_beyond_the_request_limit_is_not_a_guess(
    t: TwoTenants,
) -> None:
    before = await _stored(t)
    _github(t).fail_find = [ListingTooLargeError()]

    check = await _check(t)

    assert (check.verdict, check.reason, check.proof) == (
        Verdict.UNVERIFIABLE,
        "listing_too_large",
        None,
    )
    assert await _stored(t) == before
    assert not await _sync_requested(t)


async def test_the_request_limit_is_the_checks_own(t: TwoTenants) -> None:
    # A limit of nothing: the first request is already one too many, and
    # it is refused before it is sent.
    check = await _check(t, max_requests=0)
    assert (check.verdict, check.reason) == (Verdict.UNVERIFIABLE, "listing_too_large")
    assert _github(t).finds == 0

    assert (await _check(t, max_requests=1)).verdict is Verdict.ADMIN


async def test_a_token_that_cannot_be_decrypted_is_the_operators_problem(
    t: TwoTenants,
) -> None:
    before = await _stored(t)
    # The key the tokens were written with is not configured any more.
    verifier = LiveAdminVerifier(
        t.world.factory,
        UserTokenService(
            t.world.factory,
            vault(DUMMY_OTHER_KEY),
            t.world.oauth,  # type: ignore[arg-type]
            t.world.clock,
        ),
        t.world.live_github(),  # type: ignore[arg-type]
        max_requests=10,
        clock=t.world.clock,
    )

    check = await verifier.verify(t.alice, t.repo_a, REPO_A_IN_4242)

    # Not a no: nothing about Alice was learned. And no outage of GitHub.
    assert (check.verdict, check.reason) == (Verdict.UNVERIFIABLE, "token_unreadable")
    assert _github(t).finds == 0
    assert await _stored(t) == before
    # Nothing is deleted: putting the key back makes the tokens readable.
    assert len(await all_credentials(t.world.factory)) == 2
    assert not await _sync_requested(t)


@pytest.mark.parametrize(
    "reason", ["incorrect_client_credentials", "unauthorized_client", "other"]
)
async def test_a_refresh_refused_for_our_own_mistake_is_not_a_no(
    t: TwoTenants, reason: str
) -> None:
    before = await _stored(t)
    await set_access_expiry(t.world.factory, t.alice.user_id, t.world.clock())
    t.world.oauth.fail = TokenRefreshRefusedError(reason, token_is_dead=False)

    check = await _check(t)

    assert (check.verdict, check.reason) == (Verdict.UNVERIFIABLE, "refresh_refused")
    assert _github(t).finds == 0
    assert await _stored(t) == before


# --- The token ----------------------------------------------------------------------


async def test_a_token_github_rejects_is_a_no_after_one_question(
    t: TwoTenants,
) -> None:
    _github(t).fail_find = [UserTokenRejectedError(), UserTokenRejectedError()]

    check = await _check(t)

    assert (check.verdict, check.reason, check.proof) == (
        Verdict.DENIED,
        "token_rejected",
        None,
    )
    # The stored token is still the rejected one: not sent a second time.
    assert _github(t).finds == 1
    assert (t.alice.user_id, REPO_A) not in await _stored(t)
    assert await _sync_requested(t)


async def test_a_401_for_a_token_that_was_replaced_meanwhile_is_asked_again(
    t: TwoTenants,
) -> None:
    replaced = "dummy-test-only-access-after-a-new-sign-in"
    t.world.token_owners[replaced] = t.alice.user_id

    github = _github(t)
    original = github.find_installation_repository

    async def rejecting_the_old_token(*args: Any, **kwargs: Any) -> Any:
        if args[0].get_secret_value() == ALICE_TOKEN:
            github.finds += 1
            github.tokens_seen.append(ALICE_TOKEN)
            # While GitHub answers 401, Alice signs in again elsewhere:
            # a new token replaces the stored one.
            await sign_in(
                t.world.factory,
                t.world.clock,
                ALICE_GITHUB_ID,
                login=ALICE_LOGIN,
                access=replaced,
            )
            raise UserTokenRejectedError()
        return await original(*args, **kwargs)

    github.find_installation_repository = rejecting_the_old_token  # type: ignore[method-assign]

    check = await _check(t)

    # The 401 was about a token that is no longer hers. The new one works.
    assert check.verdict is Verdict.ADMIN
    assert github.tokens_seen[-2:] == [ALICE_TOKEN, replaced]
    assert (t.alice.user_id, REPO_A) in await _stored(t)


async def test_a_second_401_ends_it_whichever_token_it_was(t: TwoTenants) -> None:
    github = _github(t)

    async def always_rejects(*args: Any, **kwargs: Any) -> Any:
        github.finds += 1
        assert github.finds <= 2, "GitHub was asked a third time"
        # Every time GitHub answers 401, the stored token has just been
        # replaced by a new sign-in: "it is a different token now" is true
        # each time, and still no reason to go on asking.
        replaced = f"dummy-test-only-access-after-sign-in-{github.finds}"
        t.world.token_owners[replaced] = t.alice.user_id
        await sign_in(
            t.world.factory,
            t.world.clock,
            ALICE_GITHUB_ID,
            login=ALICE_LOGIN,
            access=replaced,
        )
        raise UserTokenRejectedError()

    github.find_installation_repository = always_rejects  # type: ignore[method-assign]

    check = await _check(t)

    assert (check.verdict, check.reason) == (Verdict.DENIED, "token_rejected")
    # Two questions, never a third.
    assert github.finds == 2


async def test_a_token_about_to_expire_is_refreshed_before_the_question(
    t: TwoTenants,
) -> None:
    t.world.token_owners[NEW_TOKEN] = t.alice.user_id
    await set_access_expiry(t.world.factory, t.alice.user_id, t.world.clock())

    check = await _check(t)

    assert check.verdict is Verdict.ADMIN
    assert len(t.world.oauth.calls) == 1
    assert _github(t).tokens_seen[-1] == NEW_TOKEN


async def test_nobody_without_a_stored_token_is_an_administrator(
    t: TwoTenants,
) -> None:
    await t.world.execute(
        "DELETE FROM user_credentials WHERE user_id = :id", id=t.alice.user_id
    )

    check = await _check(t)

    assert (check.verdict, check.reason, check.proof) == (
        Verdict.DENIED,
        "no_token",
        None,
    )
    assert _github(t).finds == 0
    assert (t.alice.user_id, REPO_A) not in await _stored(t)


async def test_a_dead_refresh_token_is_a_no(t: TwoTenants) -> None:
    await set_access_expiry(t.world.factory, t.alice.user_id, t.world.clock())
    t.world.oauth.fail = TokenRefreshRefusedError(
        "bad_refresh_token", token_is_dead=True
    )

    check = await _check(t)

    assert (check.verdict, check.reason) == (Verdict.DENIED, "no_token")
    assert _github(t).finds == 0


# --- No lock is held while GitHub is asked -------------------------------------------


async def test_no_transaction_is_open_while_github_is_asked(live: TwoTenants) -> None:
    """While the question is out, another connection takes every row the
    check could have locked, without waiting. A lock or an open
    transaction would be held for as long as GitHub takes to answer."""
    taken: list[str] = []

    async def take_everything() -> None:
        async with live.world.factory() as session, session.begin():
            for table, column in (
                ("users", "id"),
                ("user_credentials", "user_id"),
                ("repo_access", "user_id"),
            ):
                await session.execute(
                    text(
                        f"SELECT 1 FROM {table} WHERE {column} = :id "  # noqa: S608
                        "FOR UPDATE NOWAIT"
                    ),
                    {"id": live.alice.user_id},
                )
                taken.append(table)
            idle = await session.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() "
                    "AND state = 'idle in transaction' AND pid <> pg_backend_pid()"
                )
            )
            assert idle.scalar_one() == 0

    _github(live).during_find = take_everything

    check = await _check(live)

    assert check.verdict is Verdict.ADMIN
    assert taken == ["users", "user_credentials", "repo_access"]


# --- What is logged ------------------------------------------------------------------


async def test_the_check_logs_ids_and_fixed_words(t: TwoTenants) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)
    _github(t).fail_find = [
        GitHubUnavailableError("rate limited", retry_after_seconds=30),
        UserRequestRefusedError(404),
    ]

    await _check(t)
    await _check(t)
    await _check(
        t, t.bob, t.repo_c, ConsentTarget(REPO_C, OTHER_INSTALLATION_ID, False)
    )

    lines = [json.loads(line) for line in buffer.getvalue().splitlines()]
    checks = [line for line in lines if line["event"] == "github_admin_check"]
    assert [
        {k: v for k, v in line.items() if k not in ("timestamp", "level", "logger")}
        for line in checks
    ] == [
        {
            "event": "github_admin_check",
            "user_id": t.alice.user_id,
            "repository_id": t.repo_a,
            "verdict": "unavailable",
            "reason": "github_rate_limited",
            "requests": 1,
        },
        {
            "event": "github_admin_check",
            "user_id": t.alice.user_id,
            "repository_id": t.repo_a,
            "verdict": "denied",
            "reason": "installation_refused",
            "requests": 1,
        },
        {
            "event": "github_admin_check",
            "user_id": t.bob.user_id,
            "repository_id": t.repo_c,
            "verdict": "denied",
            "reason": "not_admin",
            "requests": 1,
        },
    ]
    logged = buffer.getvalue()
    for secret in (ALICE_TOKEN, ALICE_LOGIN, "dummy-test-only", "Bearer"):
        assert secret not in logged, secret


# --- Building it from the settings -------------------------------------------------


def test_without_the_settings_for_github_there_is_no_verifier(
    make_settings: Any, session_factory: SessionFactory, app_key_file: Path
) -> None:
    app = {
        "github_app_client_id": CLIENT_ID,
        "github_app_private_key_path": app_key_file,
    }
    secret = {"github_app_client_secret": DUMMY_CLIENT_SECRET}
    key = {"token_encryption_keys": DUMMY_KEY}
    # (The settings refuse a client secret without a client id, so that
    # combination cannot even be built.)
    for incomplete in ({}, key, {**app, **key}, {**app, **secret}):
        settings: Settings = make_settings(**incomplete)
        made = build_live_admin_verifier(settings, session_factory, limits=None)
        assert made is None

    settings = make_settings(**app, **secret, **key, consent_check_max_requests=7)
    verifier = build_live_admin_verifier(settings, session_factory, limits=None)
    assert isinstance(verifier, LiveAdminVerifier)
    assert verifier._max_requests == 7


@pytest.mark.parametrize("value", [0, -1, 51, 1000])
def test_the_request_limit_has_bounds(make_settings: Any, value: int) -> None:
    with pytest.raises(ValueError, match="consent_check_max_requests"):
        make_settings(consent_check_max_requests=value)


def test_the_request_limit_defaults_to_ten(make_settings: Any) -> None:
    assert make_settings().consent_check_max_requests == 10
    assert make_settings(consent_check_max_requests=1).consent_check_max_requests == 1
    assert make_settings(consent_check_max_requests=50).consent_check_max_requests == 50


async def test_the_stand_in_refuses_a_token_nobody_owns() -> None:
    # A guard on the test double itself: a question with an unknown token
    # must fail loudly, never be answered by somebody else's GitHub.
    routed = RoutedGitHub(lambda token: None)

    with pytest.raises(AssertionError, match="no stand-in user owns"):
        await routed.find_installation_repository(
            SecretStr("dummy-test-only-unknown"), 1, 1, RequestBudget(1, 1.0)
        )


def test_errors_of_the_client_are_separate_kinds() -> None:
    # The verdicts rest on this: a refusal is never an outage.
    kinds: list[type[GitHubAppError]] = [
        GitHubUnavailableError,
        ListingTooLargeError,
        UserRequestRefusedError,
        UserTokenRejectedError,
        TokenRefreshRefusedError,
    ]
    for kind in kinds:
        for other in kinds:
            assert kind is other or not issubclass(kind, other), (kind, other)
