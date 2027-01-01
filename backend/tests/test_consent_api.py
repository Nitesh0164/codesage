"""``GET /api/v1/consent-text`` over HTTP.

No database: the text comes from the code, the session from a stand-in.
"""

import ast
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app.api.routes import consent as consent_routes
from app.core.config import Settings
from app.core.consent_text import CONSENT_TEXTS
from app.main import create_app
from app.services.consents import ConsentService
from support.accounts import MemorySessions
from support.keys import DUMMY_KEY
from support.oauth import BASE_URL, CLIENT_ID, DUMMY_CLIENT_SECRET

SettingsFactory = Callable[..., Settings]

CONSENT_TEXT = "/api/v1/consent-text"
COOKIE = "codesage_session"
V1 = CONSENT_TEXTS["v1"]


def _serve(app: FastAPI) -> MemorySessions:
    """What the startup would put on the app, without its connections."""
    sessions = MemorySessions()
    app.state.session_service = sessions
    app.state.consent_service = ConsentService(
        text_version=app.state.settings.consent_text_version
    )
    return sessions


def _browser(app: FastAPI, token: str | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=BASE_URL,
        cookies={COOKIE: token} if token else {},
    )


@pytest.fixture
def sessions(app: FastAPI) -> MemorySessions:
    return _serve(app)


async def test_a_signed_in_user_reads_the_text_they_would_accept(
    app: FastAPI, sessions: MemorySessions
) -> None:
    async with _browser(app, sessions.add()) as browser:
        response = await browser.get(CONSENT_TEXT)

    assert response.status_code == 200
    # The whole answer: exactly the registered text, word for word.
    assert response.json() == {"version": "v1", "title": V1.title, "body": V1.body}
    assert "OpenAI's API" in response.json()["body"]
    assert "Secret detection is not guaranteed." in response.json()["body"]
    assert "cannot be recalled" in response.json()["body"]


async def test_the_answer_is_the_same_for_everybody(
    app: FastAPI, sessions: MemorySessions
) -> None:
    one = sessions.add(user_id=1, github_user_id=31337, login="one")
    two = sessions.add(user_id=2, github_user_id=42424, login="two")

    async with _browser(app, one) as first, _browser(app, two) as second:
        answers = [await first.get(CONSENT_TEXT), await second.get(CONSENT_TEXT)]

    assert answers[0].text == answers[1].text
    # ... and it names nobody.
    assert "one" not in answers[0].json()["title"]
    assert "31337" not in answers[0].text


async def test_without_a_session_the_answer_is_401(
    app: FastAPI, sessions: MemorySessions
) -> None:
    async with _browser(app) as nobody, _browser(app, "not-a-session") as stranger:
        answers = [await nobody.get(CONSENT_TEXT), await stranger.get(CONSENT_TEXT)]

    assert [r.status_code for r in answers] == [401, 401]
    assert {r.json()["error"]["code"] for r in answers} == {"unauthorized"}
    assert all("OpenAI" not in r.text for r in answers)


async def test_the_answer_is_never_stored(
    app: FastAPI, sessions: MemorySessions
) -> None:
    # The text changes when CONSENT_TEXT_VERSION does. A browser that kept
    # the old one would let somebody "accept" words they never saw.
    async with _browser(app, sessions.add()) as browser, _browser(app) as nobody:
        answers = [await browser.get(CONSENT_TEXT), await nobody.get(CONSENT_TEXT)]

    assert [r.status_code for r in answers] == [200, 401]
    assert {r.headers["cache-control"] for r in answers} == {"no-store"}
    assert all("set-cookie" not in r.headers for r in answers)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_the_route_only_reads(
    app: FastAPI, sessions: MemorySessions, method: str
) -> None:
    # Giving consent is Phase 3.2. Nothing here can change anything.
    async with _browser(app, sessions.add()) as browser:
        response = await browser.request(method, CONSENT_TEXT)

    assert response.status_code == 405


async def test_nothing_in_the_request_chooses_the_text(
    app: FastAPI, sessions: MemorySessions
) -> None:
    async with _browser(app, sessions.add()) as browser:
        answers = [
            await browser.get(CONSENT_TEXT, params={"version": "v2"}),
            await browser.get(CONSENT_TEXT, headers={"X-Consent-Version": "v2"}),
            await browser.get(f"{CONSENT_TEXT}/v2"),
        ]

    # The version comes from the settings of this installation only.
    assert [r.status_code for r in answers] == [200, 200, 404]
    assert [r.json()["version"] for r in answers[:2]] == ["v1", "v1"]


async def test_the_route_does_not_exist_where_nobody_can_sign_in(
    make_settings: SettingsFactory, app_key_file: Path
) -> None:
    app = create_app(
        make_settings(
            app_env="production",
            github_app_client_id=CLIENT_ID,
            github_app_private_key_path=app_key_file,
            github_app_client_secret=DUMMY_CLIENT_SECRET,
            github_webhook_secret="w" * 32,
            app_base_url="https://codesage.example",
            token_encryption_keys=DUMMY_KEY,
        )
    )
    sessions = _serve(app)

    async with _browser(app, sessions.add()) as browser:
        response = await browser.get(CONSENT_TEXT)

    # Local-only until the deployment (Phase 13.4), like /me.
    assert response.status_code == 404
    # The session was not even looked up.
    assert sessions.asked == []


async def test_the_startup_takes_the_text_from_the_settings(
    make_settings: SettingsFactory,
) -> None:
    app = create_app(make_settings(consent_text_version="v1"))

    # The real startup; it opens no connection.
    async with app.router.lifespan_context(app):
        service = app.state.consent_service
        assert isinstance(service, ConsentService)
        assert service.current_version == "v1"
        assert service.current_text() is V1


def test_the_answer_has_exactly_these_fields() -> None:
    assert set(consent_routes.ConsentTextResponse.model_fields) == {
        "version",
        "title",
        "body",
    }


def test_the_route_module_reaches_for_nothing_but_the_text() -> None:
    tree = ast.parse(Path(consent_routes.__file__).read_text(encoding="utf-8"))
    imported = sorted(
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    )

    # No database, no data layer, no GitHub: it passes on to the services.
    assert imported == [
        "app.api.deps",
        "app.api.rate_limits",
        "app.api.routes.repos",
        "app.services.consents",
        "app.services.sessions",
        "datetime",
        "fastapi",
        "pydantic",
        "typing",
    ]
    assert not [node for node in ast.walk(tree) if isinstance(node, ast.Import)]
