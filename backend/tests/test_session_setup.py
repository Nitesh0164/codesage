"""Guards for Phase 2.2: rules about the code itself, checked by reading it.

They fail when somebody later logs a token, stores one in the clear, or
builds a second way around the rules. No database, no network.
"""

import ast
import dataclasses
import io
import json
from collections.abc import Callable
from pathlib import Path

import structlog
from sqlalchemy import LargeBinary

import app
from app.core.config import Settings
from app.core.logging import configure_logging
from app.main import create_app
from app.models import User, UserCredential, UserSession
from app.repositories.user_credentials import StoredCredential
from app.services.login import NewSession
from app.services.sessions import SignedInUser
from support.keys import DUMMY_KEY, DUMMY_OLD_KEY
from support.oauth import DUMMY_SESSION

SettingsFactory = Callable[..., Settings]

SOURCE_DIR = Path(app.__file__).resolve().parent

# Everything Phase 2.2 added or changed that touches tokens or sessions.
SESSION_MODULES = (
    "auth/token_cipher.py",
    "auth/session_tokens.py",
    "auth/csrf.py",
    "repositories/users.py",
    "repositories/user_credentials.py",
    "repositories/sessions.py",
    "services/accounts.py",
    "services/credentials.py",
    "services/sessions.py",
    "api/deps.py",
    "api/routes/me.py",
    "jobs/sessions.py",
    "cli/new_key.py",
    "cli/rotate_keys.py",
)

# What a log line of these modules may carry: ids, counts, yes/no, and
# fixed words. Nothing else, ever.
LOG_FIELDS = {
    "user_id",
    "github_user_id",
    "new_user",
    "refreshable",
    "ended_over_limit",
    "reason",
    "error_type",
    "deleted",
    "checked",
    "reencrypted",
    "already_current",
    "unreadable",
}

# The value of a log field, written out. A new log call has to be added
# here on purpose, where a reviewer sees it.
LOG_VALUES = {
    "user_id",
    "stored.user_id",
    "user.id",
    "user.user_id",
    "created",
    "tokens.refresh_token is not None",
    "ended",
    "problem",
    "problem.value",
    "deleted",
    "report.checked",
    "report.reencrypted",
    "report.already_current",
    "report.unreadable",
}


def _calls(relative: str) -> list[ast.Call]:
    tree = ast.parse((SOURCE_DIR / relative).read_text(encoding="utf-8"))
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call)]


def _imports(relative: str) -> set[str]:
    tree = ast.parse((SOURCE_DIR / relative).read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


# --- Logs -----------------------------------------------------------------------------


def test_log_calls_carry_ids_counts_and_fixed_words_only() -> None:
    events: list[str] = []
    for relative in SESSION_MODULES:
        for call in _calls(relative):
            if not ast.unparse(call.func).startswith("log."):
                continue
            where = f"{relative}:{call.lineno}"
            # The event name is a fixed word, never built from data.
            (event,) = call.args
            assert isinstance(event, ast.Constant), where
            assert isinstance(event.value, str), where
            events.append(event.value)
            for keyword in call.keywords:
                assert keyword.arg in LOG_FIELDS, where
                assert ast.unparse(keyword.value) in LOG_VALUES, where

    assert sorted(events) == [
        # A sign-in whose sync job could not be queued (Phase 2.3).
        "access_sync_not_queued",
        "csrf_rejected",
        "encryption_keys_rotated",
        "ended_sessions_purged",
        "session_check_unavailable",
        "session_purge_error",
        "user_signed_in",
        "user_signed_out",
        "user_tokens_unreadable",
    ]


def test_exceptions_are_never_logged_or_printed_as_text() -> None:
    for relative in SESSION_MODULES:
        source = ast.unparse(
            ast.parse((SOURCE_DIR / relative).read_text(encoding="utf-8"))
        )
        # str(exc) of a database or crypto error may quote a statement, a
        # connection address or a value. Only its type name is used.
        for forbidden in (
            "str(exc)",
            "repr(exc)",
            "{exc}",
            "exc_info",
            "log.exception(",
            "traceback",
        ):
            assert forbidden not in source, f"{relative}: {forbidden}"


def test_only_the_new_key_command_prints_a_key() -> None:
    printing = [
        relative
        for relative in SESSION_MODULES
        if "sys.stdout" in (SOURCE_DIR / relative).read_text(encoding="utf-8")
        or "print(" in (SOURCE_DIR / relative).read_text(encoding="utf-8")
    ]

    # The two commands print; no service, route or repository does.
    assert printing == ["cli/new_key.py", "cli/rotate_keys.py"]
    rotate = (SOURCE_DIR / "cli/rotate_keys.py").read_text(encoding="utf-8")
    # The rotation prints counts. It never touches a key's value.
    assert "get_secret_value" not in rotate
    assert "out(key" not in rotate


async def test_startup_log_says_whether_encryption_is_configured_and_no_key(
    make_settings: SettingsFactory,
) -> None:
    for keys, expected in ((None, False), (f"{DUMMY_KEY},{DUMMY_OLD_KEY}", True)):
        application = create_app(make_settings(token_encryption_keys=keys))
        buffer = io.StringIO()
        async with application.router.lifespan_context(application):
            configure_logging("INFO", "json", stream=buffer)
        # Logging is redirected after start-up, so read the flag the same
        # way the log line does.
        assert bool(application.state.settings.encryption_keys()) is expected
        assert DUMMY_KEY not in buffer.getvalue()

    source = (SOURCE_DIR / "main.py").read_text(encoding="utf-8")
    assert "storage_encryption_configured=bool(settings.encryption_keys())" in source


# --- Nothing secret prints itself -----------------------------------------------------


def test_objects_that_hold_a_secret_hide_it_when_printed() -> None:
    hidden = {
        NewSession: {"token"},
        SignedInUser: {"csrf_token"},
        StoredCredential: {"access_token_encrypted", "refresh_token_encrypted"},
    }
    for cls, expected in hidden.items():
        not_shown = {field.name for field in dataclasses.fields(cls) if not field.repr}
        assert not_shown == expected, cls.__name__

    session = NewSession(token=DUMMY_SESSION, max_age_seconds=60)
    assert DUMMY_SESSION not in repr(session)
    assert DUMMY_SESSION not in str(session)


def test_me_answer_is_built_from_named_fields_only() -> None:
    source = (SOURCE_DIR / "api/routes/me.py").read_text(encoding="utf-8")

    # Not `MeResponse(**vars(user))`, not `model_validate(user)`: a new
    # attribute on the signed-in user must not reach the answer by itself.
    for shortcut in ("**", "model_validate", "from_attributes", "asdict", "__dict__"):
        assert shortcut not in source, shortcut
    assert "response_model=MeResponse" in source


# --- What the tables can hold ---------------------------------------------------------


def test_session_table_has_a_hash_column_and_no_token_column() -> None:
    columns = {column.name: column for column in UserSession.__table__.columns}

    assert set(columns) == {
        "id",
        "user_id",
        "token_sha256",
        "created_at",
        "last_seen_at",
        "expires_at",
        "revoked_at",
    }
    # Bytes of a hash, unique: there is no place a token would fit.
    assert isinstance(columns["token_sha256"].type, LargeBinary)
    assert columns["token_sha256"].unique is True


def test_token_columns_are_named_as_ciphertext() -> None:
    columns = {column.name for column in UserCredential.__table__.columns}

    assert columns == {
        "user_id",
        "access_token_encrypted",
        "access_token_expires_at",
        "refresh_token_encrypted",
        "refresh_token_expires_at",
        "created_at",
        "updated_at",
    }
    # The user table has no token column at all.
    assert not [c.name for c in User.__table__.columns if "token" in c.name]


def test_only_the_credential_service_and_the_recorder_use_the_cipher() -> None:
    users = sorted(
        path.relative_to(SOURCE_DIR).as_posix()
        for path in SOURCE_DIR.rglob("*.py")
        if "app.auth.token_cipher" in _imports(path.relative_to(SOURCE_DIR).as_posix())
    )

    # Two services encrypt and decrypt; two commands build the cipher or a
    # key. No route, no repository, no job sees a key or a plain token.
    assert users == [
        "cli/new_key.py",
        "cli/rotate_keys.py",
        "services/accounts.py",
        "services/credentials.py",
    ]


def test_repositories_only_ever_see_ciphertext() -> None:
    for relative in (
        "repositories/users.py",
        "repositories/user_credentials.py",
        "repositories/sessions.py",
    ):
        imported = _imports(relative)

        assert not {name for name in imported if name.startswith("app.auth")}, relative
        assert not {name for name in imported if name.startswith("cryptography")}
        assert "pydantic" not in imported, relative
        assert "hashlib" not in imported, relative


def test_session_tokens_are_hashed_in_one_place() -> None:
    hashing = sorted(
        path.relative_to(SOURCE_DIR).as_posix()
        for path in SOURCE_DIR.rglob("*.py")
        if "session_token_hash(" in path.read_text(encoding="utf-8")
    )

    # The module that defines it, and the two services that look a session
    # up or create one. Routes hand the cookie value on and nothing more.
    assert hashing == [
        "auth/session_tokens.py",
        "services/accounts.py",
        "services/sessions.py",
    ]


# --- One transaction per unit of work -------------------------------------------------


def test_services_open_transactions_and_repositories_never_do() -> None:
    for relative in (
        "repositories/users.py",
        "repositories/user_credentials.py",
        "repositories/sessions.py",
    ):
        source = (SOURCE_DIR / relative).read_text(encoding="utf-8")
        for forbidden in (".commit(", ".begin(", ".rollback(", ".begin_nested("):
            assert forbidden not in source, f"{relative}: {forbidden}"

    for relative in (
        "services/accounts.py",
        "services/credentials.py",
        "services/sessions.py",
    ):
        tree = ast.parse((SOURCE_DIR / relative).read_text(encoding="utf-8"))
        source = ast.unparse(tree)
        # Every database session is opened together with its transaction:
        # the work is committed as a whole at the end of the block, or
        # rolled back as a whole when anything in it raises.
        opened = source.count("self._sessions() as session")
        assert opened > 0, relative
        assert source.count("self._sessions() as session, session.begin()") == opened
        assert ".commit(" not in source, relative


def test_session_limit_is_enforced_under_the_user_row_lock() -> None:
    source = (SOURCE_DIR / "repositories/users.py").read_text(encoding="utf-8")

    # ON CONFLICT DO UPDATE locks the user's row until the transaction
    # ends. Two sign-ins of one user therefore run one after the other,
    # which is what makes "count, then end the oldest" safe.
    assert "on_conflict_do_update(" in source
    assert "on_conflict_do_nothing(" not in source


def test_dummy_key_material_never_appears_in_source() -> None:
    for path in SOURCE_DIR.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert DUMMY_KEY not in text, path.name
        assert "dummy-test-only" not in text, path.name


def test_poe_tasks_exist_for_both_commands() -> None:
    pyproject = (SOURCE_DIR.parents[1] / "pyproject.toml").read_text(encoding="utf-8")

    assert "new-encryption-key" in pyproject
    assert "rotate-encryption-keys" in pyproject


def test_log_redaction_would_blank_a_token_field_anyway() -> None:
    # The second line of defence: even if somebody did log a field named
    # after a token, a session, a cookie or a key, its value is blanked.
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    structlog.get_logger("test").info(
        "probe",
        session_token=DUMMY_SESSION,
        csrf=DUMMY_SESSION,
        x_csrf_header=DUMMY_SESSION,
        access_token_encrypted=DUMMY_SESSION,
        encryption_key=DUMMY_KEY,
        old_encryption_keys=[DUMMY_OLD_KEY],
        fernet=DUMMY_KEY,
        set_cookie=DUMMY_SESSION,
        user_id=7,
    )

    (event,) = (json.loads(line) for line in buffer.getvalue().splitlines())
    for value in (DUMMY_SESSION, DUMMY_KEY, DUMMY_OLD_KEY):
        assert value not in buffer.getvalue()
    # What is harmless stays readable.
    assert event["user_id"] == 7
    assert event["encryption_key"] == "[REDACTED]"
