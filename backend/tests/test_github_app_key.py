"""Loading the GitHub App private key, and the App JWT signed with it.

Every key in this file is generated in memory during the test run. No real
key is involved and no key file exists in the repository.
"""

import io
import os
import pickle
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from app.core.logging import configure_logging
from app.github.app_jwt import JWT_CLOCK_DRIFT, JWT_LIFETIME, create_app_jwt
from app.github.app_key import (
    MAX_KEY_FILE_BYTES,
    AppPrivateKey,
    discover_repository_roots,
    load_app_private_key,
)
from app.github.errors import GitHubAppKeyError

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
CLIENT_ID = "Iv23liTESTONLY"

KeyWriter = Callable[[bytes], Path]


def _pem(key: rsa.RSAPrivateKey | ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


@pytest.fixture
def write_key(tmp_path: Path) -> KeyWriter:
    """Write bytes to a key file in a temporary folder outside the repository."""

    def _write(content: bytes) -> Path:
        path = tmp_path / "app.private-key.pem"
        path.write_bytes(content)
        return path

    return _write


# --- Loading -----------------------------------------------------------------


def test_loads_a_valid_rsa_key(
    write_key: KeyWriter, rsa_private_key_pem: bytes
) -> None:
    key = load_app_private_key(write_key(rsa_private_key_pem))

    assert isinstance(key, AppPrivateKey)
    assert key.bits == 2048


def test_loads_the_pkcs8_format_too(
    write_key: KeyWriter, rsa_private_key: rsa.RSAPrivateKey
) -> None:
    assert load_app_private_key(write_key(_pem(rsa_private_key))).bits == 2048


def test_key_object_cannot_be_printed_or_pickled(
    app_private_key: AppPrivateKey, rsa_private_key_pem: bytes
) -> None:
    shown = f"{app_private_key!r} {app_private_key} {[app_private_key]}"

    assert shown.count("AppPrivateKey(<hidden>)") == 3
    assert "BEGIN" not in shown
    assert not hasattr(app_private_key, "__dict__")
    with pytest.raises(TypeError, match="cannot be pickled"):
        pickle.dumps(app_private_key)
    # No public attribute or method gives the key or its PEM text back.
    public = {name for name in dir(app_private_key) if not name.startswith("_")}
    assert public == {"bits", "sign_jwt"}


def test_relative_path_is_refused() -> None:
    with pytest.raises(GitHubAppKeyError, match="absolute path"):
        load_app_private_key(Path("keys/app.pem"))


def test_missing_file_is_refused_without_naming_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.pem"

    with pytest.raises(GitHubAppKeyError) as caught:
        load_app_private_key(missing)

    assert "does not exist" in str(caught.value)
    assert str(tmp_path) not in str(caught.value)


def test_directory_is_refused(tmp_path: Path) -> None:
    with pytest.raises(GitHubAppKeyError, match="must point to a file"):
        load_app_private_key(tmp_path)


def test_oversized_file_is_refused_before_it_is_parsed(write_key: KeyWriter) -> None:
    with pytest.raises(GitHubAppKeyError, match="too large"):
        load_app_private_key(write_key(b"x" * (MAX_KEY_FILE_BYTES + 1)))


@pytest.mark.parametrize("content", [b"", b"this is not a key"])
def test_garbage_is_refused(write_key: KeyWriter, content: bytes) -> None:
    with pytest.raises(GitHubAppKeyError, match="not an unencrypted PEM private key"):
        load_app_private_key(write_key(content))


def test_damaged_key_is_refused_without_echoing_the_content(
    write_key: KeyWriter, rsa_private_key_pem: bytes
) -> None:
    # A real PEM frame around a body that is not a key. Built from the
    # throwaway key at run time, so no key-shaped text lives in this file.
    first, *_, last = rsa_private_key_pem.splitlines()
    damaged = b"\n".join([first, b"bm90IGEga2V5", last, b""])

    with pytest.raises(GitHubAppKeyError) as caught:
        load_app_private_key(write_key(damaged))

    message = str(caught.value)
    assert "not an unencrypted PEM private key" in message
    assert "bm90IGEga2V5" not in message
    # The library's own exception is not attached either.
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True


def test_encrypted_key_is_refused(
    write_key: KeyWriter, rsa_private_key: rsa.RSAPrivateKey
) -> None:
    encrypted = rsa_private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.BestAvailableEncryption(b"passphrase"),
    )

    with pytest.raises(GitHubAppKeyError, match="unencrypted"):
        load_app_private_key(write_key(encrypted))


def test_non_rsa_key_is_refused(write_key: KeyWriter) -> None:
    elliptic = ec.generate_private_key(ec.SECP256R1())

    with pytest.raises(GitHubAppKeyError, match="must be an RSA private key"):
        load_app_private_key(write_key(_pem(elliptic)))


def test_short_rsa_key_is_refused(write_key: KeyWriter) -> None:
    # Deliberately weak: this test proves that such a key is refused.
    weak = rsa.generate_private_key(public_exponent=65537, key_size=1024)  # noqa: S505

    with pytest.raises(GitHubAppKeyError, match="at least 2048 bits"):
        load_app_private_key(write_key(_pem(weak)))


# --- The key must live outside the repository ----------------------------------


def test_repository_root_is_discovered_from_the_installed_package() -> None:
    assert REPO_ROOT in discover_repository_roots()


def test_no_repository_root_where_there_is_no_git_folder(tmp_path: Path) -> None:
    assert discover_repository_roots([tmp_path]) == []


def test_key_inside_the_repository_is_refused(
    tmp_path: Path, rsa_private_key_pem: bytes
) -> None:
    repository = tmp_path / "repo"
    (repository / ".git").mkdir(parents=True)
    key_file = repository / "config" / "app.pem"
    key_file.parent.mkdir()
    key_file.write_bytes(rsa_private_key_pem)

    with pytest.raises(GitHubAppKeyError, match="inside the repository"):
        load_app_private_key(key_file, discover_repository_roots([repository]))


def test_key_in_the_real_repository_is_refused_by_default(
    rsa_private_key_pem: bytes,
) -> None:
    # Uses the real default (no explicit roots). `*.pem` is ignored by git,
    # and the file is removed again even if the assertion fails.
    key_file = REPO_ROOT / "backend" / "tmp-test-only-key.pem"
    key_file.write_bytes(rsa_private_key_pem)
    try:
        with pytest.raises(GitHubAppKeyError, match="inside the repository"):
            load_app_private_key(key_file)
    finally:
        key_file.unlink()


def test_path_is_resolved_before_the_location_check(
    tmp_path: Path, rsa_private_key_pem: bytes
) -> None:
    # Written as "<outside>/../repo/app.pem": the text starts outside the
    # repository, the file it names is inside.
    repository = tmp_path / "repo"
    (repository / ".git").mkdir(parents=True)
    (repository / "app.pem").write_bytes(rsa_private_key_pem)
    outside = tmp_path / "outside"
    outside.mkdir()
    sneaky = outside / ".." / "repo" / "app.pem"

    with pytest.raises(GitHubAppKeyError, match="inside the repository"):
        load_app_private_key(sneaky, [repository])


def test_symlink_from_outside_into_the_repository_is_refused(
    tmp_path: Path, rsa_private_key_pem: bytes
) -> None:
    repository = tmp_path / "repo"
    (repository / ".git").mkdir(parents=True)
    real_file = repository / "app.pem"
    real_file.write_bytes(rsa_private_key_pem)
    link = tmp_path / "outside-link.pem"
    try:
        link.symlink_to(real_file)
    except OSError:
        pytest.skip("creating symbolic links needs extra rights on this Windows")

    # The link is outside; the file it resolves to is inside.
    with pytest.raises(GitHubAppKeyError, match="inside the repository"):
        load_app_private_key(link, [repository])


def test_symlink_inside_the_repository_to_a_key_outside_is_refused(
    tmp_path: Path, rsa_private_key_pem: bytes
) -> None:
    repository = tmp_path / "repo"
    (repository / ".git").mkdir(parents=True)
    real_file = tmp_path / "outside.pem"
    real_file.write_bytes(rsa_private_key_pem)
    link = repository / "link.pem"
    try:
        link.symlink_to(real_file)
    except OSError:
        pytest.skip("creating symbolic links needs extra rights on this Windows")

    with pytest.raises(GitHubAppKeyError, match="inside the repository"):
        load_app_private_key(link, [repository])


def test_key_next_to_but_outside_the_repository_is_accepted(
    tmp_path: Path, rsa_private_key_pem: bytes
) -> None:
    repository = tmp_path / "repo"
    (repository / ".git").mkdir(parents=True)
    # "repo-keys" starts with "repo" but is a different folder.
    sibling = tmp_path / "repo-keys"
    sibling.mkdir()
    key_file = sibling / "app.pem"
    key_file.write_bytes(rsa_private_key_pem)

    assert load_app_private_key(key_file, [repository]).bits == 2048


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes only")
def test_world_readable_key_file_logs_a_warning_without_the_path(
    write_key: KeyWriter, rsa_private_key_pem: bytes
) -> None:
    path = write_key(rsa_private_key_pem)
    path.chmod(0o644)
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    load_app_private_key(path)

    logged = buffer.getvalue()
    assert "github_app_key_file_readable_by_others" in logged
    assert "0o644" in logged
    assert str(path) not in logged


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes only")
def test_private_key_file_logs_no_warning(
    write_key: KeyWriter, rsa_private_key_pem: bytes
) -> None:
    path = write_key(rsa_private_key_pem)
    path.chmod(0o600)
    buffer = io.StringIO()
    configure_logging("INFO", "json", stream=buffer)

    load_app_private_key(path)

    assert buffer.getvalue() == ""


# --- App JWT -------------------------------------------------------------------


def test_jwt_is_signed_with_rs256_and_verifies_with_the_public_key(
    app_private_key: AppPrivateKey, rsa_private_key: rsa.RSAPrivateKey
) -> None:
    token = create_app_jwt(app_private_key, CLIENT_ID, NOW)

    assert jwt.get_unverified_header(token) == {"alg": "RS256", "typ": "JWT"}
    claims = jwt.decode(
        token,
        rsa_private_key.public_key(),
        algorithms=["RS256"],
        options={"verify_exp": False, "verify_iat": False},
    )
    assert claims == {
        "iss": CLIENT_ID,
        "iat": int((NOW - JWT_CLOCK_DRIFT).timestamp()),
        "exp": int((NOW + JWT_LIFETIME).timestamp()),
    }


def test_jwt_respects_githubs_time_rules(app_private_key: AppPrivateKey) -> None:
    token = create_app_jwt(app_private_key, CLIENT_ID, NOW)
    claims = jwt.decode(token, options={"verify_signature": False})

    # Issued 60 seconds in the past, to survive a slightly fast clock.
    assert claims["iat"] == int(NOW.timestamp()) - 60
    # GitHub: "no more than 10 minutes into the future".
    assert timedelta(seconds=claims["exp"] - int(NOW.timestamp())) < timedelta(
        minutes=10
    )
    # Only the three claims GitHub asks for; nothing about us beyond that.
    assert set(claims) == {"iss", "iat", "exp"}


def test_jwt_from_another_key_does_not_verify(
    app_private_key: AppPrivateKey,
) -> None:
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = create_app_jwt(app_private_key, CLIENT_ID, NOW)

    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(
            token,
            other.public_key(),
            algorithms=["RS256"],
            options={"verify_exp": False},
        )


def test_jwt_needs_a_timezone_aware_time(app_private_key: AppPrivateKey) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        create_app_jwt(app_private_key, CLIENT_ID, NOW.replace(tzinfo=None))
