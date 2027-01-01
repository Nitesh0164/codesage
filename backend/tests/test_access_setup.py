"""Phase 2.3 around the edges: settings, the ``access-check`` command, what
the tables refuse, and rules about the code itself (checked by reading it).

The command is driven as the developer drives it, against the throwaway
test database; GitHub is the mock router, the local API a recording fake.
"""

import argparse
import ast
import json
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import SecretStr, ValidationError
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

import app
from app.cli import access_check
from app.core.clock import utc_now
from app.core.config import Settings
from app.github.oauth import ACCESS_TOKEN_URL
from app.github.webhook_check import Answer
from app.github.webhook_events import DELIVERY_HEADER, EVENT_HEADER
from app.github.webhook_signature import SIGNATURE_HEADER, compute_signature
from app.models import PERMISSION_LEVELS, RepoAccess, User
from app.services.access_sync import AccessSyncOutcome
from app.services.user_tokens import UserAccessToken
from support.access import (
    StubGitHub,
    StubOAuth,
    access_rows,
    flags_for,
    install,
    sign_in,
    sync_service,
    user_row,
)
from support.accounts import (
    MovingClock,
    SessionFactory,
    active_sessions,
    all_credentials,
)
from support.budget import BUDGET_TABLES
from support.connection_guard import expecting_refusals
from support.database import (
    APP_TABLES,
    TEST_DB_SETTINGS,
    downgrade_test_database,
    upgrade_test_database,
)
from support.installations import (
    INSTALLATION_ID,
    LOGIN_MARKER,
    REPO_A,
    REPO_B,
    REPO_NAME_MARKER,
)
from support.keys import DUMMY_KEY
from support.oauth import (
    CLIENT_ID,
    DUMMY_CLIENT_SECRET,
    GITHUB_USER_ID,
    LOGIN_NAME,
    token_answer,
)
from support.webhooks import WEBHOOK_SECRET

SettingsFactory = Callable[..., Settings]

SOURCE_DIR = Path(app.__file__).resolve().parent
REPO_ROOT = SOURCE_DIR.parents[2]
API = "https://api.github.com"

# Never printed, never logged: tokens, the client secret, the key, names.
NEVER_SHOWN = (
    "dummy-test-only",
    DUMMY_CLIENT_SECRET,
    DUMMY_KEY,
    WEBHOOK_SECRET,
    LOGIN_NAME,
    LOGIN_MARKER,
    REPO_NAME_MARKER,
)


# --- Settings ------------------------------------------------------------------------


def test_access_settings_default_to_the_approved_values(
    make_settings: SettingsFactory,
) -> None:
    settings = make_settings()

    assert settings.access_sync_interval_minutes == 15
    assert settings.access_max_age_minutes == 45


@pytest.mark.parametrize(
    ("interval", "max_age"),
    [(5, 10), (15, 30), (15, 45), (60, 120), (60, 240)],
)
def test_access_settings_accept_sensible_pairs(
    make_settings: SettingsFactory, interval: int, max_age: int
) -> None:
    settings = make_settings(
        access_sync_interval_minutes=interval, access_max_age_minutes=max_age
    )

    assert settings.access_max_age_minutes >= 2 * settings.access_sync_interval_minutes


@pytest.mark.parametrize(
    ("interval", "max_age", "message"),
    [
        # Syncing every few seconds would spend the user's GitHub quota.
        (4, 45, "access_sync_interval_minutes"),
        (0, 45, "access_sync_interval_minutes"),
        (61, 240, "access_sync_interval_minutes"),
        # "Never expires" is not a setting.
        (15, 241, "access_max_age_minutes"),
        (15, 0, "access_max_age_minutes"),
        (5, 9, "access_max_age_minutes"),
        # One failed sync must not cost a user their access.
        (15, 29, "at least twice"),
        (30, 45, "at least twice"),
        (60, 119, "at least twice"),
    ],
)
def test_access_settings_refuse_values_that_defeat_their_purpose(
    make_settings: SettingsFactory, interval: int, max_age: int, message: str
) -> None:
    with pytest.raises(ValidationError) as caught:
        make_settings(
            access_sync_interval_minutes=interval, access_max_age_minutes=max_age
        )

    assert message in str(caught.value)


def test_env_example_documents_both_settings_with_their_defaults() -> None:
    lines = (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()

    assert "ACCESS_SYNC_INTERVAL_MINUTES=15" in lines
    assert "ACCESS_MAX_AGE_MINUTES=45" in lines


# --- The command: reading its arguments -----------------------------------------------


def test_command_without_option_only_shows() -> None:
    options = access_check.parse([])

    assert vars(options) == {
        "sync": None,
        "refresh": None,
        "revoke_event": None,
        "record_installations": None,
    }


@pytest.mark.parametrize(
    "argv",
    [
        ["--sync"],
        ["--sync", "0"],
        ["--sync", "-3"],
        ["--sync", "abc"],
        ["--sync", "1.5"],
        ["--sync", str(2**63)],
        ["--sync", "1", "--refresh", "1"],
        ["--revoke-event", "1", "--record-installations", "1"],
        ["--delete-everything"],
        ["7"],
    ],
)
def test_command_refuses_arguments_it_does_not_understand(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        access_check.parse(argv)

    assert stopped.value.code == 2
    assert "usage: access-check" in capsys.readouterr().err


def test_command_accepts_the_largest_id_the_database_can_hold() -> None:
    assert access_check.parse(["--sync", str(2**63 - 1)]).sync == 2**63 - 1
    assert isinstance(access_check.parse(["--refresh", "7"]), argparse.Namespace)


@pytest.mark.parametrize(
    ("delta", "words"),
    [
        (timedelta(seconds=59), "under a minute"),
        (timedelta(minutes=1), "1 min"),
        (timedelta(minutes=59, seconds=59), "59 min"),
        (timedelta(hours=1), "1 h"),
        (timedelta(hours=7, minutes=41), "7 h 41 min"),
        (timedelta(days=1), "1 d"),
        (timedelta(days=2, hours=3, minutes=20), "2 d 3 h"),
        (timedelta(minutes=-5), "5 min"),
    ],
)
def test_durations_are_written_in_words(delta: timedelta, words: str) -> None:
    assert access_check._span(delta) == words


# --- The command: against the test database -------------------------------------------


@pytest.fixture
def settings(make_settings: SettingsFactory, app_key_file: Path) -> Settings:
    return make_settings(
        **TEST_DB_SETTINGS,
        github_app_client_id=CLIENT_ID,
        github_app_private_key_path=app_key_file,
        github_app_client_secret=DUMMY_CLIENT_SECRET,
        token_encryption_keys=DUMMY_KEY,
        github_webhook_secret=WEBHOOK_SECRET,
    )


@pytest.fixture
def clock() -> MovingClock:
    # The command reads the real clock, so the test data is made "now".
    return MovingClock(utc_now())


class LocalApi:
    """Stands in for the local API: records what the command posts."""

    def __init__(self, status_code: int = 202) -> None:
        self.status_code = status_code
        self.posted: list[tuple[bytes, dict[str, str]]] = []

    async def __call__(self, body: bytes, headers: dict[str, str]) -> Answer:
        self.posted.append((body, headers))
        return Answer(self.status_code, "accepted" if self.status_code == 202 else None)


async def _run(
    settings: Settings, *argv: str, api: LocalApi | None = None
) -> tuple[int, str]:
    lines: list[str] = []
    code = await access_check.run(settings, argv, lines.append, api or LocalApi())
    printed = "\n".join(lines)
    for value in NEVER_SHOWN:
        assert value not in printed, value
    return code, printed


def _mock_listings(router: respx.MockRouter, **repositories: str) -> None:
    router.get(f"{API}/user/installations").mock(
        return_value=httpx.Response(
            200,
            json={
                "total_count": 1,
                "installations": [
                    {
                        "id": INSTALLATION_ID,
                        "account": {"id": 9001, "login": LOGIN_MARKER, "type": "User"},
                        "repository_selection": "selected",
                        "updated_at": "2026-12-01T12:00:00Z",
                        "suspended_at": None,
                    }
                ],
            },
        )
    )
    router.get(f"{API}/user/installations/{INSTALLATION_ID}/repositories").mock(
        return_value=httpx.Response(
            200,
            json={
                "total_count": len(repositories),
                "repositories": [
                    {
                        "id": int(name[1:]),
                        "full_name": f"{REPO_NAME_MARKER}/{name}",
                        "private": True,
                        "permissions": flags_for(permission),
                    }
                    for name, permission in repositories.items()
                ],
            },
        )
    )


async def test_command_says_so_when_nobody_has_signed_in(
    settings: Settings, committing_sessions: SessionFactory
) -> None:
    code, printed = await _run(settings)

    assert (code, printed) == (0, "No user has signed in yet.")


async def test_command_shows_ids_times_and_counts_and_changes_nothing(
    settings: Settings, committing_sessions: SessionFactory, clock: MovingClock
) -> None:
    alice = await sign_in(committing_sessions, clock)
    bob = await sign_in(committing_sessions, clock, 42424, refresh=None)
    await install(committing_sessions, clock, REPO_A, REPO_B)
    github = StubGitHub().grant(INSTALLATION_ID, r701="admin", r702="read")
    service = sync_service(committing_sessions, github, StubOAuth(), clock)
    assert await service.sync_user(alice) is AccessSyncOutcome.SYNCED
    before = await user_row(committing_sessions, alice)

    code, printed = await _run(settings)

    assert code == 0
    assert "Users shown: 2 (newest sign-in first)" in printed
    assert f"user {alice} (GitHub id {GITHUB_USER_ID})" in printed
    assert f"user {bob} (GitHub id 42424)" in printed
    assert "yes, access token valid for 7 h 59 min, renewable" in printed
    assert "yes, access token valid for 7 h 59 min, not renewable" in printed
    assert "signed-in browsers:     1" in printed
    assert (
        "last complete sync:     under a minute ago (counts; limit 45 min)" in printed
    )
    assert "last complete sync:     never (no access until the first sync)" in printed
    assert "waiting:                nothing requested" in printed
    assert "waiting:                a sync is requested" in printed
    assert "repositories visible:   2 (admin 1, read 1)" in printed
    assert "repositories visible:   0" in printed
    # Looking is not touching.
    after = await user_row(committing_sessions, alice)
    assert (after.access_synced_at, after.access_sync_requested_at) == (
        before.access_synced_at,
        before.access_sync_requested_at,
    )


async def test_command_says_when_the_last_sync_is_too_old_to_count(
    settings: Settings, committing_sessions: SessionFactory, clock: MovingClock
) -> None:
    clock.advance(minutes=-50)
    alice = await sign_in(committing_sessions, clock)
    await install(committing_sessions, clock, REPO_A)
    github = StubGitHub().grant(INSTALLATION_ID, r701="admin")
    service = sync_service(committing_sessions, github, StubOAuth(), clock)
    await service.sync_user(alice)
    assert len(await access_rows(committing_sessions)) == 1

    code, printed = await _run(settings)

    assert code == 0
    assert "50 min ago: TOO OLD, counts for nothing (limit 45 min)" in printed
    # The row is still stored, and it is worth nothing.
    assert "repositories visible:   0" in printed


async def test_command_shows_a_waiting_time_after_a_failure(
    settings: Settings, committing_sessions: SessionFactory, clock: MovingClock
) -> None:
    alice = await sign_in(committing_sessions, clock)
    async with committing_sessions() as session, session.begin():
        await session.execute(
            text("UPDATE users SET access_sync_retry_at = :at WHERE id = :id"),
            {"at": utc_now() + timedelta(minutes=5, seconds=30), "id": alice},
        )

    _, printed = await _run(settings)

    assert "a sync is requested; after a failure, not before 5 min from now" in printed


async def test_command_shows_a_user_without_stored_tokens(
    settings: Settings, committing_sessions: SessionFactory, clock: MovingClock
) -> None:
    alice = await sign_in(committing_sessions, clock)
    async with committing_sessions() as session, session.begin():
        await session.execute(
            text("DELETE FROM user_credentials WHERE user_id = :id"), {"id": alice}
        )

    _, printed = await _run(settings)

    assert "stored GitHub tokens:   none (the user has to sign in again)" in printed


async def test_sync_option_asks_github_and_shows_the_result(
    settings: Settings,
    committing_sessions: SessionFactory,
    clock: MovingClock,
    http_mock: respx.MockRouter,
) -> None:
    alice = await sign_in(committing_sessions, clock)
    await install(committing_sessions, clock, REPO_A, REPO_B)
    _mock_listings(http_mock, r701="maintain", r702="triage")

    code, printed = await _run(settings, "--sync", str(alice))

    assert code == 0
    assert f"Sync of user {alice}: synced" in printed
    assert "repositories visible:   2 (maintain 1, triage 1)" in printed
    assert await access_rows(committing_sessions) == {
        (alice, REPO_A): "maintain",
        (alice, REPO_B): "triage",
    }


async def test_sync_option_reports_a_failure_in_one_word(
    settings: Settings,
    committing_sessions: SessionFactory,
    clock: MovingClock,
    http_mock: respx.MockRouter,
) -> None:
    alice = await sign_in(committing_sessions, clock)
    http_mock.get(f"{API}/user/installations").mock(
        return_value=httpx.Response(429, json={}, headers={"retry-after": "600"})
    )

    code, printed = await _run(settings, "--sync", str(alice))

    assert code == 0
    assert f"Sync of user {alice}: rate_limited" in printed
    assert "after a failure, not before 9 min from now" in printed


async def test_sync_option_for_an_unknown_user_changes_nothing(
    settings: Settings, committing_sessions: SessionFactory
) -> None:
    code, printed = await _run(settings, "--sync", "999")

    assert code == 0
    assert "Sync of user 999: no_token" in printed
    assert "No user has signed in yet." in printed


async def test_refresh_option_stores_the_new_pair_and_prints_no_token(
    settings: Settings,
    committing_sessions: SessionFactory,
    clock: MovingClock,
    http_mock: respx.MockRouter,
) -> None:
    alice = await sign_in(committing_sessions, clock)
    (before,) = await all_credentials(committing_sessions)
    route = http_mock.post(ACCESS_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json=token_answer(
                access_token="dummy-test-only-next-access",  # noqa: S106
                refresh_token="dummy-test-only-next-refresh",  # noqa: S106
            ),
        )
    )

    code, printed = await _run(settings, "--refresh", str(alice))

    assert code == 0
    assert (
        f"Refresh of user {alice}: GitHub issued a new pair; it is stored." in printed
    )
    # Forced: the token was good for eight more hours and was renewed anyway.
    assert route.call_count == 1
    sent = json.loads(route.calls.last.request.content)
    assert sent["refresh_token"] == f"dummy-test-only-refresh-of-{GITHUB_USER_ID}"
    (after,) = await all_credentials(committing_sessions)
    assert after.access_token_encrypted != before.access_token_encrypted
    assert after.refresh_token_encrypted != before.refresh_token_encrypted


async def test_refresh_option_does_not_claim_a_refresh_that_did_not_happen(
    settings: Settings, committing_sessions: SessionFactory, clock: MovingClock
) -> None:
    # Tokens that do not expire come without a refresh token.
    alice = await sign_in(committing_sessions, clock, refresh=None)
    (before,) = await all_credentials(committing_sessions)

    # No route is mocked: a request to GitHub would fail the test.
    code, printed = await _run(settings, "--refresh", str(alice))

    assert code == 0
    assert f"Refresh of user {alice}: nothing to renew with" in printed
    assert "issued a new pair" not in printed
    (after,) = await all_credentials(committing_sessions)
    assert after.access_token_encrypted == before.access_token_encrypted


@pytest.mark.parametrize(
    ("answer", "message", "tokens_left", "logins_left"),
    [
        # Dead refresh token: access is ended, and the command says why.
        (
            httpx.Response(200, json={"error": "bad_refresh_token"}),
            "no usable token (refresh_refused)",
            0,
            0,
        ),
        # Our own configuration is wrong: nothing is deleted.
        (
            httpx.Response(200, json={"error": "incorrect_client_credentials"}),
            "refused the token refresh",
            1,
            1,
        ),
        (httpx.Response(503), "HTTP 503", 1, 1),
    ],
    ids=["dead", "misconfigured", "outage"],
)
async def test_refresh_option_says_what_went_wrong(
    settings: Settings,
    committing_sessions: SessionFactory,
    clock: MovingClock,
    http_mock: respx.MockRouter,
    answer: httpx.Response,
    message: str,
    tokens_left: int,
    logins_left: int,
) -> None:
    alice = await sign_in(committing_sessions, clock)
    http_mock.post(ACCESS_TOKEN_URL).mock(return_value=answer)

    code, printed = await _run(settings, "--refresh", str(alice))

    assert code == 4
    assert f"Refresh of user {alice} failed:" in printed
    assert message in printed
    assert len(await all_credentials(committing_sessions)) == tokens_left
    assert len(await active_sessions(committing_sessions)) == logins_left


async def test_revoke_event_option_sends_one_correctly_signed_event(
    settings: Settings,
) -> None:
    api = LocalApi()

    code, printed = await _run(settings, "--revoke-event", "31337", api=api)

    assert code == 0
    ((body, headers),) = api.posted
    assert json.loads(body) == {"action": "revoked", "sender": {"id": 31337}}
    assert headers[EVENT_HEADER] == "github_app_authorization"
    # Signed over exactly the bytes that are sent.
    assert headers[SIGNATURE_HEADER] == compute_signature(
        WEBHOOK_SECRET.encode("utf-8"), body
    )
    assert f"delivery {headers[DELIVERY_HEADER]}: HTTP 202 accepted" in printed
    assert "Nothing was revoked at GitHub" in printed


async def test_revoke_event_option_needs_no_database_and_reports_a_refusal(
    make_settings: SettingsFactory,
) -> None:
    # No database behind these settings at all.
    settings = make_settings(
        postgres_host="127.0.0.1", postgres_port=1, github_webhook_secret=WEBHOOK_SECRET
    )

    code, printed = await _run(
        settings, "--revoke-event", "31337", api=LocalApi(status_code=503)
    )

    assert code == 5
    assert "HTTP 503" in printed
    assert "The API did not accept it" in printed


async def test_revoke_event_option_without_a_secret_sends_nothing(
    make_settings: SettingsFactory,
) -> None:
    api = LocalApi()

    code, printed = await _run(make_settings(), "--revoke-event", "31337", api=api)

    assert code == 2
    assert "GITHUB_WEBHOOK_SECRET is not set" in printed
    assert api.posted == []


async def test_record_installations_option_sends_what_github_lists(
    settings: Settings,
    committing_sessions: SessionFactory,
    clock: MovingClock,
    http_mock: respx.MockRouter,
) -> None:
    alice = await sign_in(committing_sessions, clock)
    _mock_listings(http_mock, r701="admin", r702="read")
    api = LocalApi()

    code, printed = await _run(settings, "--record-installations", str(alice), api=api)

    assert code == 0
    assert f"GitHub lists 1 installation(s) for user {alice}." in printed
    assert f"installation {INSTALLATION_ID}: 2 repositories" in printed
    assert "Sent 1 event(s)." in printed
    ((body, headers),) = api.posted
    assert headers[EVENT_HEADER] == "installation"
    assert headers[SIGNATURE_HEADER] == compute_signature(
        WEBHOOK_SECRET.encode("utf-8"), body
    )
    event = json.loads(body)
    assert event["action"] == "created"
    assert event["installation"]["id"] == INSTALLATION_ID
    assert [r["id"] for r in event["repositories"]] == [REPO_A, REPO_B]
    # The event is what GitHub would have sent: no permission of the user
    # and no token travels in it.
    assert "permissions" not in body.decode("utf-8")
    assert "dummy-test-only" not in body.decode("utf-8")
    # Sending is all it does: it writes no row itself.
    assert await access_rows(committing_sessions) == {}


async def test_record_installations_option_skips_suspended_installations(
    settings: Settings,
    committing_sessions: SessionFactory,
    clock: MovingClock,
    http_mock: respx.MockRouter,
) -> None:
    alice = await sign_in(committing_sessions, clock)
    http_mock.get(f"{API}/user/installations").mock(
        return_value=httpx.Response(
            200,
            json={
                "total_count": 1,
                "installations": [
                    {
                        "id": INSTALLATION_ID,
                        "account": {"id": 9001, "login": LOGIN_MARKER, "type": "User"},
                        "repository_selection": "all",
                        "updated_at": "2026-12-01T12:00:00Z",
                        "suspended_at": "2026-12-02T12:00:00Z",
                    }
                ],
            },
        )
    )
    api = LocalApi()

    code, printed = await _run(settings, "--record-installations", str(alice), api=api)

    assert code == 0
    assert f"installation {INSTALLATION_ID}: suspended, skipped" in printed
    assert api.posted == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"app_env": "production", "app_base_url": "https://codesage.example"},
        {"app_base_url": "https://codesage.example"},
    ],
    ids=["production", "not-this-machine"],
)
async def test_record_installations_option_is_refused_anywhere_but_locally(
    make_settings: SettingsFactory,
    committing_sessions: SessionFactory,
    clock: MovingClock,
    app_key_file: Path,
    overrides: dict[str, str],
) -> None:
    alice = await sign_in(committing_sessions, clock)
    settings = make_settings(
        **TEST_DB_SETTINGS,
        github_app_client_id=CLIENT_ID,
        github_app_private_key_path=app_key_file,
        github_app_client_secret=DUMMY_CLIENT_SECRET,
        token_encryption_keys=DUMMY_KEY,
        github_webhook_secret=WEBHOOK_SECRET,
        **overrides,
    )
    api = LocalApi()

    # No route is mocked: a request to GitHub would fail the test.
    code, printed = await _run(settings, "--record-installations", str(alice), api=api)

    assert code == 2
    assert "Refused: this command only runs against a local development" in printed
    assert api.posted == []


async def test_record_installations_option_reports_github_and_api_failures(
    settings: Settings,
    committing_sessions: SessionFactory,
    clock: MovingClock,
    http_mock: respx.MockRouter,
) -> None:
    alice = await sign_in(committing_sessions, clock)
    _mock_listings(http_mock, r701="admin")

    code, printed = await _run(
        settings,
        "--record-installations",
        str(alice),
        api=LocalApi(status_code=401),
    )
    assert code == 5
    assert "The API did not accept every event" in printed

    http_mock.get(f"{API}/user/installations").mock(return_value=httpx.Response(502))
    code, printed = await _run(settings, "--record-installations", str(alice))
    assert code == 4
    assert "Could not ask GitHub:" in printed
    assert "HTTP 502" in printed

    code, printed = await _run(settings, "--record-installations", "999")
    assert code == 4
    assert "no usable token (not_stored)" in printed


async def test_command_explains_itself_when_sign_in_is_not_configured(
    make_settings: SettingsFactory,
) -> None:
    code, printed = await _run(make_settings(**TEST_DB_SETTINGS))

    assert code == 2
    assert "Sign-in is not configured" in printed


async def test_command_names_only_the_error_type_when_the_database_is_down(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    settings = make_settings(
        postgres_host="127.0.0.1",
        postgres_port=1,
        github_app_client_id=CLIENT_ID,
        github_app_private_key_path=app_key_file,
        github_app_client_secret=DUMMY_CLIENT_SECRET,
        token_encryption_keys=DUMMY_KEY,
    )

    with expecting_refusals(as_outage=True) as refusals:
        code, printed = await _run(settings)

    # Only the dead service was asked for, and nothing else.
    assert {(r.kind, r.part, r.found) for r in refusals} == {
        ("PostgreSQL", "port", "1")
    }
    assert code == 3
    assert "The command could not run (" in printed
    assert "uv run poe db-upgrade" in printed
    # No address, no user name, no password of the connection.
    assert "127.0.0.1" not in printed
    assert settings.postgres_user not in printed


def test_poe_task_runs_the_command_from_the_repository_root() -> None:
    import tomllib

    pyproject = tomllib.loads(
        (SOURCE_DIR.parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    )
    task = pyproject["tool"]["poe"]["tasks"]["access-check"]

    assert task["cmd"] == "python -m app.cli.access_check"
    # From the repository root, where the developer's .env is.
    assert task["cwd"] == ".."


# --- What the tables refuse -----------------------------------------------------------


async def _insert_access(
    factory: SessionFactory, user_id: int, permission: str
) -> None:
    async with factory() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO repo_access "
                "(user_id, repository_id, installation_id, permission, synced_at) "
                "SELECT :user, r.id, r.installation_id, :permission, now() "
                "FROM repositories r ORDER BY r.id LIMIT 1"
            ),
            {"user": user_id, "permission": permission},
        )


@pytest.mark.parametrize("permission", ["owner", "ADMIN", "", "none", "admin "])
async def test_database_refuses_a_permission_github_does_not_have(
    session_factory: SessionFactory, permission: str
) -> None:
    clock = MovingClock()
    alice = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)

    with pytest.raises(IntegrityError, match="ck_repo_access_permission_known"):
        await _insert_access(session_factory, alice, permission)


async def test_database_holds_one_row_per_user_and_repository(
    session_factory: SessionFactory,
) -> None:
    clock = MovingClock()
    alice = await sign_in(session_factory, clock)
    await install(session_factory, clock, REPO_A)
    await _insert_access(session_factory, alice, "read")

    # A second row could say "admin" next to "read". There is no second row.
    with pytest.raises(IntegrityError, match="pk_repo_access"):
        await _insert_access(session_factory, alice, "admin")


@pytest.mark.parametrize("parent", ["users", "repositories"])
async def test_access_rows_never_outlive_what_they_point_to(
    committing_sessions: SessionFactory, parent: str
) -> None:
    clock = MovingClock()
    alice = await sign_in(committing_sessions, clock)
    await install(committing_sessions, clock, REPO_A)
    await _insert_access(committing_sessions, alice, "admin")
    assert len(await access_rows(committing_sessions)) == 1

    async with committing_sessions() as session, session.begin():
        await session.execute(text(f"DELETE FROM {parent}"))  # noqa: S608

    async with committing_sessions() as session:
        left = await session.execute(text("SELECT count(*) FROM repo_access"))
    assert left.scalar_one() == 0


async def test_fourth_migration_adds_and_removes_only_the_access_table_and_columns(
    db_engine: AsyncEngine, db_schema: None
) -> None:
    new_columns = {
        "access_synced_at",
        "access_sync_requested_at",
        "access_sync_retry_at",
    }

    async def look() -> tuple[set[str], set[str]]:
        async with db_engine.connect() as connection:
            return await connection.run_sync(
                lambda sync: (
                    set(inspect(sync).get_table_names()),
                    {c["name"] for c in inspect(sync).get_columns("users")},
                )
            )

    await downgrade_test_database(db_engine, "0003")
    try:
        tables, columns = await look()
        # Without what this migration and the later ones add.
        later = {"repo_access", "audit_log", "repo_consents", "review_runs"}
        later |= {"consent_text_activations", "pull_requests", *BUDGET_TABLES}
        later |= {"findings", "tool_calls", "generated_tests"}
        later |= {"sandbox_executions"}
        assert tables == {"alembic_version", *APP_TABLES} - later
        assert not columns & new_columns
    finally:
        await upgrade_test_database(db_engine)

    tables, columns = await look()
    assert tables == {"alembic_version", *APP_TABLES}
    assert new_columns <= columns
    async with db_engine.connect() as connection:
        keys, indexes = await connection.run_sync(
            lambda sync: (
                inspect(sync).get_foreign_keys("repo_access"),
                inspect(sync).get_indexes("repo_access"),
            )
        )
    assert {key["referred_table"] for key in keys} == {
        "users",
        "repositories",
        "installations",
    }
    assert {key["options"]["ondelete"] for key in keys} == {"CASCADE"}
    assert sorted(index["column_names"] for index in indexes) == [
        ["installation_id"],
        ["repository_id"],
    ]


def test_model_knows_exactly_the_five_github_roles_weakest_first() -> None:
    assert PERMISSION_LEVELS == ("read", "triage", "write", "maintain", "admin")
    assert {column.name for column in RepoAccess.__table__.columns} == {
        "user_id",
        "repository_id",
        "installation_id",
        "permission",
        "synced_at",
    }
    # Every column is required: a row without a time could never expire.
    assert not [c.name for c in RepoAccess.__table__.columns if c.nullable]
    # No column on the user that could hold a permission or a repository.
    assert not [c.name for c in User.__table__.columns if "permission" in c.name]


# --- Rules about the code -------------------------------------------------------------

ACCESS_MODULES = (
    "github/user_api.py",
    "repositories/repo_access.py",
    "services/user_tokens.py",
    "services/access_sync.py",
    "services/revocation.py",
    "jobs/access.py",
    "cli/access_check.py",
)

# What a log line of these modules may carry: ids, counts and fixed words.
LOG_FIELDS = {
    "user_id",
    "reason",
    "result",
    "detail",
    "error_type",
    "rows",
    "retry_in_seconds",
    "repositories_removed",
    "logins_ended",
    "installations_seen",
    "installations_known",
    "installations_refused",
    "repositories_listed",
    "requests",
    "granted",
    "removed",
    "skipped",
}

# The value of a log field, written out. A new log call has to be added
# here on purpose, where a reviewer sees it.
LOG_VALUES = {
    "user_id",
    "problem",
    "expired",
    "detail",
    "outcome.value",
    "reason.value",
    "exc.reason",
    "'rejected_by_github'",
    "'not_due'",
    "int(wait.total_seconds())",
    "ended.repositories_removed",
    "ended.logins_ended",
    "0 if ended is None else ended.repositories_removed",
    "0 if ended is None else ended.logins_ended",
    "listing.installations_seen",
    "listing.installations_known",
    "listing.installations_refused",
    "listing.repositories_listed",
    "budget.used",
    "result.granted",
    "result.removed",
    "result.skipped",
}


def _tree(relative: str) -> ast.Module:
    return ast.parse((SOURCE_DIR / relative).read_text(encoding="utf-8"))


def _imports(relative: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(_tree(relative)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def _function(relative: str, name: str) -> str:
    """The source of one function or method, without comments."""
    for node in ast.walk(_tree(relative)):
        if not isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
            continue
        if node.name == name:
            return ast.unparse(node)
    raise AssertionError(f"{relative}: no function {name}")


def test_log_calls_carry_ids_counts_and_fixed_words_only() -> None:
    events: set[str] = set()
    for relative in ACCESS_MODULES:
        for call in ast.walk(_tree(relative)):
            if not isinstance(call, ast.Call):
                continue
            if not ast.unparse(call.func).startswith("log."):
                continue
            where = f"{relative}:{call.lineno}"
            (event,) = call.args
            assert isinstance(event, ast.Constant), where
            assert isinstance(event.value, str), where
            events.add(event.value)
            for keyword in call.keywords:
                assert keyword.arg in LOG_FIELDS, f"{where}: {keyword.arg}"
                value = ast.unparse(keyword.value)
                assert value in LOG_VALUES, f"{where}: {value}"

    assert sorted(events) == [
        "access_dispatch_error",
        "access_sync_failed",
        "access_sync_job_arguments_invalid",
        "access_sync_job_error",
        "access_sync_skipped",
        "access_sync_stale",
        "access_synced",
        "expired_access_removed",
        "github_access_ended",
        "user_token_refresh_refused",
        "user_token_refreshed",
    ]


def test_no_log_field_of_these_modules_would_be_blanked_by_the_filter() -> None:
    # A field the log filter blanks ("...token...", "...session...") would
    # show up as [REDACTED] and hide a count somebody needs. The names
    # are chosen so the filter has nothing to do.
    from app.core.logging import _SECRET_KEY_PARTS

    for field in LOG_FIELDS:
        assert not [part for part in _SECRET_KEY_PARTS if part in field], field


def test_an_exception_is_shown_as_text_only_when_we_wrote_that_text() -> None:
    for relative in ACCESS_MODULES:
        tree = _tree(relative)
        source = ast.unparse(tree)
        for forbidden in (
            "repr(exc)",
            "{exc}",
            "exc_info",
            "log.exception(",
            "traceback",
        ):
            assert forbidden not in source, f"{relative}: {forbidden}"
        for handler in ast.walk(tree):
            if not isinstance(handler, ast.ExceptHandler):
                continue
            if "str(exc)" not in ast.unparse(handler):
                continue
            # Only our own GitHub errors: their text is one of our fixed
            # phrases. A database or network error is named by its type.
            assert relative == "cli/access_check.py", relative
            assert handler.type is not None
            assert ast.unparse(handler.type) == "GitHubAppError", relative


def test_only_the_command_prints_and_it_never_unwraps_a_secret() -> None:
    printing = [
        relative
        for relative in ACCESS_MODULES
        if "sys.stdout" in (SOURCE_DIR / relative).read_text(encoding="utf-8")
        or "print(" in (SOURCE_DIR / relative).read_text(encoding="utf-8")
    ]
    assert printing == ["cli/access_check.py"]

    command = ast.unparse(_tree("cli/access_check.py"))
    # The one secret it handles is the webhook secret, to sign with.
    assert command.count("get_secret_value()") == 1
    assert "github_webhook_secret.get_secret_value()" in command
    for name in (".login", "full_name", "avatar", ".name"):
        assert name not in command, name


def test_layers_keep_to_themselves() -> None:
    # The GitHub client knows nothing of the database or the services.
    for module in _imports("github/user_api.py"):
        assert not module.startswith(
            ("sqlalchemy", "app.models", "app.repositories", "app.services", "arq")
        ), module
    # The services talk to GitHub through our clients, never by themselves,
    # and they know nothing of the queue or of HTTP routes.
    for relative in (
        "services/user_tokens.py",
        "services/access_sync.py",
        "services/revocation.py",
    ):
        for module in _imports(relative):
            assert not module.startswith(
                ("httpx", "githubkit", "arq", "fastapi", "redis", "app.api", "app.jobs")
            ), f"{relative}: {module}"
            assert module != "app.auth.token_cipher", relative
    # The job hands over to the service and touches no table itself.
    for module in _imports("jobs/access.py"):
        assert not module.startswith(("sqlalchemy", "app.models", "app.repositories"))
    # No route reads or writes access rows in this phase.
    for path in (SOURCE_DIR / "api").rglob("*.py"):
        relative = path.relative_to(SOURCE_DIR).as_posix()
        for module in _imports(relative):
            assert "access_sync" not in module, relative
            assert "repo_access" not in module, relative
            assert "user_tokens" not in module, relative


def test_github_client_never_retries_caches_or_follows_redirects() -> None:
    source = ast.unparse(_tree("github/user_api.py"))

    # A retry would spend the user's quota behind the caller's back; a
    # cache could serve yesterday's permissions; a redirect would carry
    # the user's token to another host.
    assert "auto_retry=False" in source
    assert "http_cache=False" in source
    assert "follow_redirects=False" in source
    assert "sleep(" not in source


def test_user_row_is_locked_before_the_token_row_everywhere() -> None:
    # One order for everybody, or two transactions can wait for each other
    # for ever: user, then tokens, then installations.
    for relative, name in (
        ("services/user_tokens.py", "_refresh"),
        ("services/access_sync.py", "_store"),
        ("services/access_sync.py", "_token_rejected"),
    ):
        source = _function(relative, name)
        user, tokens = source.find("lock_user("), source.find("lock_credential(")
        assert 0 <= user < tokens, f"{relative}:{name}"

    # The sign-in takes the user row first as well (its upsert locks it).
    sign_in_source = ast.unparse(_tree("services/accounts.py"))
    assert sign_in_source.find("upsert_github_user(") < sign_in_source.find(
        "save_credential("
    )
    # And a webhook marks the sender (a user row) before it locks the
    # installation.
    for name in ("on_installation", "on_installation_repositories"):
        source = _function("services/installations.py", name)
        sender, installation = (
            source.find("_request_sender_sync("),
            source.find("lock_installation("),
        )
        assert 0 <= sender < installation, name


def test_no_database_transaction_is_open_while_github_is_asked_for_listings() -> None:
    (listing,) = [
        node
        for node in ast.walk(_tree("services/access_sync.py"))
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_list"
    ]
    transactions = [
        ast.unparse(node)
        for node in ast.walk(listing)
        if isinstance(node, ast.AsyncWith)
    ]

    # Up to 40 requests and 90 seconds: far too long to hold a connection.
    # The one short read in between is closed before GitHub is asked again.
    assert ast.unparse(listing).count("await self.github.") == 2
    assert len(transactions) == 1
    assert "self.github." not in transactions[0]
    assert "lock_" not in ast.unparse(listing)


def test_refresh_is_one_request_inside_the_lock_and_never_in_a_loop() -> None:
    module = ast.unparse(_tree("services/user_tokens.py"))
    assert module.count(".refresh_tokens(") == 1

    for name in ("_refresh", "_exchange"):
        function = _function("services/user_tokens.py", name)
        for loop in ("for ", "while ", "retry", "sleep("):
            assert loop not in function, f"{name}: {loop}"
    # The other service never refreshes by itself; it asks the token service.
    assert ".refresh_tokens(" not in ast.unparse(_tree("services/access_sync.py"))


def test_only_one_refusal_name_means_the_token_is_dead() -> None:
    source = ast.unparse(_tree("github/oauth.py"))

    assert "_DEAD_REFRESH_TOKEN = 'bad_refresh_token'" in source
    assert source.count("token_is_dead=") == 1
    assert "token_is_dead=reason == _DEAD_REFRESH_TOKEN" in source


def test_a_sync_stores_only_after_checking_that_it_is_not_stale() -> None:
    store = _function("services/access_sync.py", "_store")

    stale = store.find("stored_as")
    newer = store.find("access_synced_at")
    write = store.find("replace_user_access(")
    assert 0 <= stale < write
    assert 0 <= newer < write
    # Both checks happen under the locks, in the transaction that writes.
    assert store.find("lock_credential(") < stale


def test_what_counts_as_access_is_decided_in_one_query() -> None:
    readers = sorted(
        path.relative_to(SOURCE_DIR).as_posix()
        for path in SOURCE_DIR.rglob("*.py")
        if "effective_access(" in path.read_text(encoding="utf-8")
    )

    # One function says what a user may see. Whoever needs to know asks it,
    # so "fresh", "latest sync", "not suspended" cannot be forgotten.
    assert readers == ["repositories/repo_access.py", "services/access_sync.py"]
    # Its conditions live in ONE statement, which the queries for signed-in
    # users (repositories/tenant.py) are built on as well, and the write
    # that records a consent (repositories/consents.py): who consents, and
    # under which installation, is read from an access row that counts.
    # The runs of a repository (repositories/review_runs.py) are read
    # through it too, and with them what belongs to a run.
    builders = sorted(
        path.relative_to(SOURCE_DIR).as_posix()
        for path in SOURCE_DIR.rglob("*.py")
        if "effective_rows(" in path.read_text(encoding="utf-8")
    )
    assert builders == [
        "repositories/consents.py",
        "repositories/repo_access.py",
        "repositories/review_runs.py",
        "repositories/tenant.py",
    ]
    assert "effective_rows(user_id, fresh_after)" in _function(
        "repositories/repo_access.py", "effective_access"
    )
    query = _function("repositories/repo_access.py", "effective_rows")
    for condition in (
        "access_synced_at > fresh_after",
        "RepoAccess.synced_at == User.access_synced_at",
        "Repository.installation_id == RepoAccess.installation_id",
        "removed_at",
        "suspended_at",
        "uninstalled_at",
    ):
        assert condition in query, condition


def test_token_holder_hides_both_values_when_printed() -> None:
    held = UserAccessToken(
        token=SecretStr("dummy-test-only-access"), stored_as="gAAAA-ciphertext"
    )

    assert "dummy-test-only-access" not in repr(held)
    assert "gAAAA-ciphertext" not in repr(held)


def test_me_shows_the_time_of_the_sync_and_nothing_about_repositories() -> None:
    from app.api.routes.me import MeResponse

    assert set(MeResponse.model_fields) == {
        "user",
        "session",
        "csrf_token",
        "access_synced_at",
        "is_admin",
        "github_app_slug",
    }
    source = ast.unparse(_tree("api/routes/me.py"))
    assert "access_synced_at: datetime | None" in source
