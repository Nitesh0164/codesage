"""Where a browser may be sent after sign-in, and PKCE. Pure functions."""

import base64
import hashlib
import string

import pytest

from app.auth.pkce import CHALLENGE_METHOD, code_challenge, new_code_verifier
from app.auth.redirects import MAX_LENGTH, join_origin, safe_next_path

BASE = "http://127.0.0.1:5174"


# --- next ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/repos",
        "/repos/7/runs/12",
        "/repos?page=2&sort=name",
        "/search?q=a%20b",
        "/a-b_c.d~e",
        "/runs/12?tab=findings+tests",
    ],
)
def test_plain_paths_are_kept(path: str) -> None:
    assert safe_next_path(path) == path


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        # Another site, in every spelling a browser accepts.
        "https://evil.example",
        "http://evil.example/",
        "//evil.example",
        "///evil.example",
        "/\\evil.example",
        "\\\\evil.example",
        "/\\/evil.example",
        "javascript:alert(1)",
        "data:text/html,x",
        "evil.example",
        "repos",
        "@evil.example",
        "/@evil.example",
        "/x:y",
        # Backslashes anywhere.
        "/a\\b",
        "/a/\\evil.example",
        # Control characters and whitespace.
        "/a\tb",
        "/a\nb",
        "/a\r\nLocation: https://evil.example",
        "/a b",
        "/a\x00b",
        "/a\x7fb",
        " /repos",
        "/\t/evil.example",
        # Fragments and non-ASCII.
        "/a#b",
        "/caf\u00e9",
        "/\u2028",
        # Dot segments and double slashes.
        "/a//b",
        "/./a",
        "/a/../b",
        "/..",
        # Back into sign-in or other machine endpoints.
        "/auth/github/login",
        "/auth/github/callback?code=x",
        "/AUTH/github/login",
        "/webhooks/github",
    ],
)
def test_everything_else_becomes_the_start_page(value: str | None) -> None:
    assert safe_next_path(value) == "/"


@pytest.mark.parametrize(
    "value",
    [
        # "//evil.example", encoded once, twice, three times and four.
        "/%2F%2Fevil.example",
        "/%2f%2fevil.example",
        "/%252F%252Fevil.example",
        "/%25252F%25252Fevil.example",
        "/%2525252F%2525252Fevil.example",
        # Even a harmless letter, if it is wrapped in too many layers.
        "/%2525252561",
        "/%2Fevil.example",
        # An encoded backslash.
        "/%5Cevil.example",
        "/%5c%5cevil.example",
        "/%255Cevil.example",
        "/a%5Cb",
        # Encoded control characters: tab, line feed, carriage return, NUL.
        "/%09/evil.example",
        "/a%0Ab",
        "/a%0D%0ALocation:%20https://evil.example",
        "/a%0d%0aSet-Cookie=x",
        "/a%00b",
        "/a%250Ab",
        "/a%7Fb",
        # Invisible Unicode: line separator, zero width space, RTL override.
        "/a%E2%80%A8b",
        "/a%E2%80%8Bb",
        "/a%E2%80%AEb",
        # Encoded dot segments, an encoded fragment, an encoded scheme.
        "/%2E%2E/admin",
        "/a/%2e%2e/%2e%2e/b",
        "/%2e/%2fevil.example",
        "/a%23b",
        # An encoded way back into sign-in.
        "/%61uth/github/login",
        "/auth%2Fgithub%2Flogin",
        # Broken or endless encodings.
        "/%",
        "/%zz",
        "/%u002Fevil",
        "/%E0%A4%A",
        "/%c0%af%c0%afevil.example",
    ],
)
def test_encoded_tricks_become_the_start_page(value: str) -> None:
    assert safe_next_path(value) == "/"


def test_long_values_are_refused_whole() -> None:
    assert safe_next_path("/" + "a" * (MAX_LENGTH - 1)) != "/"
    assert safe_next_path("/" + "a" * MAX_LENGTH) == "/"


def test_harmless_encoding_survives_unchanged() -> None:
    # Returned as written, not in its decoded form.
    assert safe_next_path("/search?q=caf%C3%A9") == "/search?q=caf%C3%A9"
    assert safe_next_path("/a%2Db") == "/a%2Db"


# --- The final address -----------------------------------------------------------


def test_target_is_the_base_address_plus_the_path() -> None:
    assert join_origin(BASE, "/repos?page=2") == f"{BASE}/repos?page=2"
    assert join_origin("https://codesage.example", "/") == "https://codesage.example/"


@pytest.mark.parametrize(
    "path",
    [
        # None of these gets past safe_next_path. If one ever did, the
        # browser must still end up on CodeSage.
        "@evil.example",
        ".evil.example",
        ":9/x",
        "evil",
        "//evil.example",
    ],
)
def test_target_never_leaves_the_base_address(path: str) -> None:
    target = join_origin(BASE, path)

    assert target == f"{BASE}/" or target.startswith(f"{BASE}/")


def test_every_safe_path_stays_on_the_site() -> None:
    for value in ("/", "/repos/7", "/a?b=c", "//evil.example", "/%2F%2Fevil.example"):
        assert join_origin(BASE, safe_next_path(value)).startswith(f"{BASE}/")


# --- PKCE --------------------------------------------------------------------


def test_verifier_is_long_random_and_url_safe() -> None:
    verifiers = {new_code_verifier() for _ in range(50)}

    assert len(verifiers) == 50
    for verifier in verifiers:
        # RFC 7636: 43 to 128 characters from the unreserved set.
        assert len(verifier) == 43
        assert set(verifier) <= set(string.ascii_letters + string.digits + "-_")


def test_challenge_is_the_s256_hash_of_the_verifier() -> None:
    # DUMMY, TEST-ONLY VALUES - not credentials: the worked example printed
    # in RFC 7636, appendix B. They only look random to the secret scanner.
    # pragma: allowlist nextline secret
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    # pragma: allowlist nextline secret
    expected = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"

    assert code_challenge(verifier) == expected
    assert CHALLENGE_METHOD == "S256"


def test_challenge_has_43_characters_and_no_padding() -> None:
    verifier = new_code_verifier()
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())

    assert code_challenge(verifier) == expected.rstrip(b"=").decode()
    assert len(code_challenge(verifier)) == 43
    assert "=" not in code_challenge(verifier)
