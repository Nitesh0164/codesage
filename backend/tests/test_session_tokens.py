"""Session tokens, their hash, the CSRF token and the CSRF check."""

import hashlib
import inspect
import string

import pytest

from app.auth import csrf, session_tokens
from app.auth.csrf import CsrfProblem, check_request, same_origin
from app.auth.session_tokens import (
    csrf_token_for,
    is_well_formed,
    new_session_token,
    session_token_hash,
)

ORIGIN = "http://127.0.0.1:5174"
SESSION = new_session_token()
TOKEN = csrf_token_for(SESSION)
URL_SAFE = set(string.ascii_letters + string.digits + "-_")


def _check(**overrides: object) -> CsrfProblem | None:
    arguments: dict[str, object] = {
        "expected_token": TOKEN,
        "presented": [TOKEN],
        "origins": [ORIGIN],
        "fetch_sites": ["same-origin"],
        "allowed_origin": ORIGIN,
    }
    arguments.update(overrides)
    return check_request(**arguments)  # type: ignore[arg-type]


# --- Session tokens ---------------------------------------------------------------


def test_session_tokens_are_long_random_and_cookie_safe() -> None:
    tokens = {new_session_token() for _ in range(200)}

    assert len(tokens) == 200
    for token in tokens:
        # 32 random bytes: 43 characters, none of which a cookie has to escape.
        assert len(token) == 43
        assert set(token) <= URL_SAFE
        assert is_well_formed(token)


def test_tokens_come_from_the_secrets_module() -> None:
    source = inspect.getsource(session_tokens)

    assert "secrets.token_urlsafe(" in source
    assert "import random" not in source
    assert "uuid" not in source


def test_hash_is_the_sha256_of_the_token() -> None:
    digest = session_token_hash(SESSION)

    assert digest == hashlib.sha256(SESSION.encode()).digest()
    assert len(digest) == 32
    # The token cannot be read off its hash.
    assert SESSION.encode() not in digest
    assert session_token_hash(new_session_token()) != digest


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "short",
        "x" * 42,
        "x" * 44,
        "x" * 42 + "!",
        "x" * 42 + " ",
        "x" * 42 + "\n",
        "x" * 42 + "é",
        "../../../../../../../../../../../../../etc/pw",
    ],
)
def test_malformed_values_are_recognised_without_a_lookup(value: str | None) -> None:
    assert is_well_formed(value) is False


# --- The CSRF token -----------------------------------------------------------------


def test_csrf_token_belongs_to_exactly_one_session() -> None:
    other = new_session_token()

    # The same session always has the same token (nothing is stored) ...
    assert csrf_token_for(SESSION) == TOKEN
    # ... and no other session shares it.
    assert csrf_token_for(other) != TOKEN
    assert len(TOKEN) == 43
    assert set(TOKEN) <= URL_SAFE


def test_csrf_token_reveals_nothing_about_the_session_token() -> None:
    # It is handed to the frontend, so it must not be the session token, its
    # plain hash, or anything those can be read from.
    assert TOKEN != SESSION
    assert SESSION not in TOKEN
    assert TOKEN.encode() != session_token_hash(SESSION)
    source = inspect.getsource(session_tokens.csrf_token_for)
    # A keyed hash (HMAC) with the session token as the key.
    assert "hmac.new(" in source
    assert "sha256" in source


# --- The check: what passes -----------------------------------------------------------


def test_request_from_our_own_page_passes() -> None:
    assert _check() is None


def test_client_without_browser_headers_passes_with_the_token() -> None:
    # A script or curl sends neither Origin nor Sec-Fetch-Site. The token is
    # the check that always applies.
    assert _check(origins=[], fetch_sites=[]) is None


@pytest.mark.parametrize(
    "fetch_site", ["same-origin", "same-site", "none", "SAME-ORIGIN"]
)
def test_other_fetch_site_values_do_not_block(fetch_site: str) -> None:
    assert _check(fetch_sites=[fetch_site]) is None


@pytest.mark.parametrize(
    ("origin", "allowed"),
    [
        ("https://codesage.example", "https://codesage.example"),
        # The browser leaves the default port out; a setting may name it.
        ("https://codesage.example", "https://codesage.example:443"),
        ("https://codesage.example:443", "https://codesage.example"),
        ("http://localhost", "http://localhost:80"),
        ("HTTPS://CodeSage.Example", "https://codesage.example"),
        ("http://[::1]:5174", "http://[::1]:5174"),
    ],
)
def test_same_origin_ignores_only_default_ports_and_case(
    origin: str, allowed: str
) -> None:
    assert same_origin(origin, allowed) is True
    assert _check(origins=[origin], allowed_origin=allowed) is None


# --- The check: what is refused -------------------------------------------------------


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example",
        "http://127.0.0.1:5175",
        "https://127.0.0.1:5174",
        "http://127.0.0.1",
        "http://localhost:5174",
        "http://127.0.0.1.evil.example:5174",
        "http://evil.example/http://127.0.0.1:5174",
        "http://127.0.0.1:5174@evil.example",
        "http://user@127.0.0.1:5174",
        "http://127.0.0.1:5174/",
        "http://127.0.0.1:5174/path",
        "http://127.0.0.1:5174?x=1",
        "http://127.0.0.1:5174#x",
        "http://127.0.0.1:notaport",
        "//127.0.0.1:5174",
        "127.0.0.1:5174",
        "ftp://127.0.0.1:5174",
        # What the browser sends from a sandboxed frame or a file.
        "null",
        "",
        " http://127.0.0.1:5174",
        "http://127.0.0.1:5174\n",
        "http://127.0.0.1:5174 http://evil.example",
    ],
)
def test_foreign_or_malformed_origin_is_refused_even_with_the_right_token(
    origin: str,
) -> None:
    assert same_origin(origin, ORIGIN) is False
    assert _check(origins=[origin]) is CsrfProblem.ORIGIN


def test_repeated_origin_header_is_refused() -> None:
    # Two values: never resolved by picking the convenient one.
    assert _check(origins=[ORIGIN, ORIGIN]) is CsrfProblem.ORIGIN
    assert _check(origins=[ORIGIN, "https://evil.example"]) is CsrfProblem.ORIGIN


@pytest.mark.parametrize(
    "fetch_sites", [["cross-site"], ["Cross-Site "], ["none", "cross-site"]]
)
def test_cross_site_request_is_refused_even_with_the_right_token(
    fetch_sites: list[str],
) -> None:
    assert _check(origins=[], fetch_sites=fetch_sites) is CsrfProblem.FETCH_SITE


@pytest.mark.parametrize("presented", [[], [""]])
def test_missing_token_is_refused(presented: list[str]) -> None:
    assert _check(presented=presented) is CsrfProblem.MISSING
    # Also when everything else about the request looks right or is absent.
    assert (
        _check(presented=presented, origins=[], fetch_sites=[]) is CsrfProblem.MISSING
    )


@pytest.mark.parametrize(
    "presented",
    [
        [csrf_token_for(new_session_token())],
        [SESSION],
        [TOKEN[:-1]],
        [TOKEN + "x"],
        [TOKEN[:-1] + ("A" if TOKEN[-1] != "A" else "B")],
        [TOKEN.swapcase()],
        [" " + TOKEN],
        ["x" * 43],
        ["é" * 43],
        [TOKEN, TOKEN],
        [TOKEN, "x" * 43],
    ],
)
def test_wrong_token_is_refused(presented: list[str]) -> None:
    assert _check(presented=presented) is CsrfProblem.MISMATCH


def test_tokens_are_compared_in_constant_time() -> None:
    source = inspect.getsource(csrf.check_request)

    assert "hmac.compare_digest(" in source
    assert "presented[0] ==" not in source
    assert "== expected_token" not in source


def test_only_three_methods_are_exempt() -> None:
    # Everything else, also a method nobody has heard of, is checked.
    assert set(csrf.SAFE_METHODS) == {"GET", "HEAD", "OPTIONS"}
    assert csrf.HEADER_NAME == "X-CSRF-Token"
