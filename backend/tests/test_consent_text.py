"""The consent text, its versions and the setting that selects one.

No database. These tests are about words: that the text says what it has
to say, that a text which was shown once never changes, and that CodeSage
does not start with a version it has no text for.
"""

import ast
import dataclasses
import re
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import CheckConstraint, String

from app.core import consent_text
from app.core.config import Settings
from app.core.consent_text import (
    CONSENT_TEXTS,
    LATEST_VERSION,
    VERSION_PATTERN,
    ConsentText,
    is_known_version,
    text_for,
)
from app.models import REVOKE_REASONS, Base
from app.services.consents import ConsentService
from app.services.retention import KEEP_CODE
from conftest import SettingsFactory

BACKEND_DIR = Path(__file__).resolve().parents[1]
SOURCE_DIR = BACKEND_DIR / "src" / "app"
REPO_ROOT = BACKEND_DIR.parent

# A copy of every text that was ever shown to anybody, one file each.
#
# If the test below fails because you edited a text: undo the edit. People
# agreed to the old words, and their consent is stored under that version.
# Add a NEW version to CONSENT_TEXTS instead, add its copy to this folder
# and set CONSENT_TEXT_VERSION to it. Everybody is then asked again.
GOLDEN_DIR = Path(__file__).resolve().parent / "golden"

V1 = CONSENT_TEXTS["v1"]


# --- A text that was shown never changes ------------------------------------------


def _golden(version: str) -> str:
    path = GOLDEN_DIR / f"consent_text_{version}.txt"
    return path.read_text(encoding="utf-8")


def test_every_registered_text_is_pinned_word_for_word() -> None:
    for version, text in CONSENT_TEXTS.items():
        # Compared as lines: a failure shows which words changed.
        assert f"{text.shown}\n".splitlines() == _golden(version).splitlines()
        assert f"{text.shown}\n" == _golden(version), version


def test_every_copy_belongs_to_a_registered_text() -> None:
    copies = sorted(path.name for path in GOLDEN_DIR.glob("consent_text_*.txt"))

    # No text without a copy, no copy without a text.
    assert copies == sorted(f"consent_text_{v}.txt" for v in CONSENT_TEXTS)


def test_what_is_pinned_is_title_and_body() -> None:
    assert V1.shown == f"{V1.title}\n\n{V1.body}"
    other_title = dataclasses.replace(V1, title=V1.title + ".")
    other_body = dataclasses.replace(V1, body=V1.body + " ")

    assert len({V1.shown, other_title.shown, other_body.shown}) == 3


def test_the_registry_and_its_texts_cannot_be_changed_at_runtime() -> None:
    with pytest.raises(TypeError):
        CONSENT_TEXTS["v2"] = V1  # type: ignore[index]
    with pytest.raises(TypeError):
        del CONSENT_TEXTS["v1"]  # type: ignore[attr-defined]
    with pytest.raises(dataclasses.FrozenInstanceError):
        V1.body = "something else"  # type: ignore[misc]


def test_each_text_is_registered_under_its_own_version() -> None:
    for version, text in CONSENT_TEXTS.items():
        assert text.version == version
        assert re.fullmatch(VERSION_PATTERN, version)
    assert LATEST_VERSION in CONSENT_TEXTS
    # The newest text is the default: "v10" comes after "v9".
    newest = max(CONSENT_TEXTS, key=lambda version: int(version[1:]))
    assert newest == LATEST_VERSION


# --- What the text has to say --------------------------------------------------------

# CLAUDE.md, consent rules: the text says that changed code is sent to
# OpenAI's API. The other sentences are what the repository owner was
# promised in the Phase 3.1 review of the wording.
_MUST_SAY = {
    "where the code goes": "sends the changed lines of code to OpenAI's API",
    "how much": "up to 60 lines around each change",
    "not everything": "does not send the whole repository",
    "secrets are looked for": "tries to find secrets",
    "detection is not guaranteed": "Secret detection is not guaranteed.",
    "a missed secret is sent": "A secret that is missed is sent to OpenAI",
    "files never sent": "Files such as .env, *.pem and *.key are never read or sent",
    "who sees the review": "visible to everyone who can see the pull request",
    "what is stored": "at most 5 lines of your code each",
    "for how long": "Stored code is deleted after 30 days",
    "third party terms": "OpenAI processes the code under its own API terms",
    "withdrawal stops new processing": "sends no more code from this repository",
    "withdrawal undoes nothing": (
        "code that was already sent to OpenAI cannot be recalled or deleted"
    ),
    "a new text asks again": "reviews stop until an administrator has accepted",
    "what ends consent": "removed from CodeSage or transferred to another owner",
    "suspension and uninstall end consent": (
        "when the CodeSage app is suspended or uninstalled"
    ),
    "no automatic restoration": "It is not restored automatically",
    "off by default": "Reviews are off for this repository until",
    "who may consent": "you are an administrator of this repository",
}


@pytest.mark.parametrize("what", sorted(_MUST_SAY))
def test_the_first_text_says(what: str) -> None:
    assert _MUST_SAY[what] in V1.body, what


def test_the_text_promises_nothing_it_cannot_keep() -> None:
    lowered = V1.body.lower()

    # Detection is best effort and OpenAI is not ours: no absolute words.
    for word in ("guarantee that", "all secrets", "never sent to", "100%", "safe"):
        assert word not in lowered, word
    assert "not guaranteed" in lowered
    assert "can miss" in lowered


def test_the_text_is_plain_and_the_same_for_every_repository() -> None:
    for text in CONSENT_TEXTS.values():
        shown = f"{text.title}\n{text.body}"
        # No placeholder that something could be filled into, no markup.
        assert not re.search(r"[{}<>\[\]`]", shown)
        assert shown.isascii()
        assert all(c.isprintable() or c == "\n" for c in shown)
        # Paragraphs by ONE empty line, no stray spaces.
        assert "\n\n\n" not in text.body
        assert all(line == line.strip() for line in text.body.split("\n"))
        assert text.body == text.body.strip()
        assert text.title == text.title.strip() and "\n" not in text.title
        assert len(text.body) < 4000


def test_the_list_of_what_codesage_does_is_a_list() -> None:
    items = [line for line in V1.body.split("\n") if line.startswith("- ")]

    assert len(items) == 4
    assert items[0].startswith("- It sends the changed lines of code to OpenAI's API")


# --- Asking for a text ----------------------------------------------------------------


def test_a_known_version_gives_its_text() -> None:
    assert text_for("v1") is V1
    assert is_known_version("v1")


@pytest.mark.parametrize(
    "version",
    ["", "v2", "v0", "v01", "V1", "1", "v1 ", " v1", "v1\n", "latest", "v-1", "v1.0"],
)
def test_a_version_without_a_text_is_refused(version: str) -> None:
    assert not is_known_version(version)
    with pytest.raises(ValueError, match="no consent text is registered") as refused:
        text_for(version)
    # What was asked for is not repeated in the message.
    assert version.strip() == "" or version.strip() not in str(refused.value)


@pytest.mark.parametrize("version", [None, 1, 1.0, True, b"v1", ["v1"], object()])
def test_only_text_can_be_a_version(version: object) -> None:
    assert not is_known_version(version)


def test_a_text_registered_under_a_malformed_name_is_not_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The database accepts only "v" + number as a version. A text that a
    # later change registers under any other name must be refused at
    # start-up, not at the first consent.
    registry = {**CONSENT_TEXTS, "latest": V1, "v1-draft": V1}
    monkeypatch.setattr(consent_text, "CONSENT_TEXTS", registry)

    assert not is_known_version("latest")
    assert not is_known_version("v1-draft")
    assert is_known_version("v1")
    with pytest.raises(ValueError, match="no consent text is registered"):
        text_for("latest")


def test_the_text_module_stands_alone() -> None:
    # The settings import it; it must not import them back, nor anything
    # else of the app.
    tree = ast.parse((SOURCE_DIR / "core" / "consent_text.py").read_text("utf-8"))
    imported = [
        node.module if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    ]

    assert not [name for name in imported if name and name.startswith("app")]
    assert set(consent_text.__dict__) >= {"CONSENT_TEXTS", "LATEST_VERSION"}


# --- The setting ----------------------------------------------------------------------


def test_the_newest_text_is_shown_unless_the_settings_say_otherwise(
    make_settings: SettingsFactory,
) -> None:
    assert make_settings().consent_text_version == LATEST_VERSION == "v1"
    assert Settings.model_fields["consent_text_version"].default == LATEST_VERSION


def test_the_setting_is_read_from_the_environment(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONSENT_TEXT_VERSION", " v1 ")

    assert make_settings().consent_text_version == "v1"


@pytest.mark.parametrize("version", ["v2", "v999", "", "  ", "V1", "one", "v1;v2"])
def test_codesage_does_not_start_with_a_version_it_has_no_text_for(
    make_settings: SettingsFactory, version: str
) -> None:
    with pytest.raises(ValidationError) as refused:
        make_settings(consent_text_version=version)

    (error,) = refused.value.errors()
    assert error["loc"] == ("consent_text_version",)
    assert "names no registered consent text" in error["msg"]


def test_the_environment_cannot_smuggle_in_a_text(
    make_settings: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only a version can be configured. There is no setting for the words.
    monkeypatch.setenv("CONSENT_TEXT", "Anything goes.")
    monkeypatch.setenv("CONSENT_TEXT_BODY", "Anything goes.")

    assert {name for name in Settings.model_fields if "consent" in name} == {
        "consent_text_version",
        # A number of requests. Not a text either.
        "consent_check_max_requests",
    }
    assert make_settings().consent_text_version == "v1"


def test_the_example_file_documents_the_setting() -> None:
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")

    (line,) = [
        line for line in example.splitlines() if line.startswith("CONSENT_TEXT_VERSION")
    ]
    assert line == f"CONSENT_TEXT_VERSION={LATEST_VERSION}"
    # The request limit of the live admin check, with the code's default.
    default = Settings.model_fields["consent_check_max_requests"].default
    assert default == 10
    assert f"CONSENT_CHECK_MAX_REQUESTS={default}" in example.splitlines()


# --- The service ----------------------------------------------------------------------


def test_the_service_knows_the_one_current_text() -> None:
    service = ConsentService(text_version="v1")

    assert service.current_version == "v1"
    assert service.current_text() is V1
    assert isinstance(service.current_text(), ConsentText)


def test_there_is_no_service_without_a_text() -> None:
    with pytest.raises(ValueError, match="no consent text is registered"):
        ConsentService(text_version="v2")


def test_the_app_takes_the_version_from_the_settings_only() -> None:
    main = (SOURCE_DIR / "main.py").read_text(encoding="utf-8")
    compact = "".join(main.split())

    assert "ConsentService(text_version=settings.consent_text_version)" in compact
    assert len(re.findall(r"(?<![A-Za-z])ConsentService\(", main)) == 1
    # The service that records consents asks that one for the version.
    assert "texts=app.state.consent_service" in compact
    # The setting is read in that one place. The two services that show
    # whether a repository is reviewed, and the one that asks for a review again, are
    # handed the version the consent
    # service holds, so all of them mean the same text.
    assert main.count("consent_text_version") == 1
    assert "current_text=app.state.consent_service.current_version" in compact
    assert compact.count("text_version=current_text") == 3
    assert compact.count("text_version=") == 4


# --- The same words in three places ---------------------------------------------------


def test_database_rules_and_code_agree_on_versions_and_reasons() -> None:
    versions = SOURCE_DIR / "migrations" / "versions"
    migration = (versions / "0006_repo_consents.py").read_text(encoding="utf-8")
    # The list of reasons as it is today (0007 added one).
    reasons_migration = (versions / "0007_consent_ends_on_suspension.py").read_text(
        encoding="utf-8"
    )
    table = Base.metadata.tables["repo_consents"]
    checks = {
        constraint.name: str(constraint.sqltext)
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }
    version_column = table.c.consent_text_version.type
    reason_column = table.c.revoke_reason.type
    assert isinstance(version_column, String)
    assert isinstance(reason_column, String)

    # The version rule: one pattern, in the text module, the model and the
    # migration.
    assert VERSION_PATTERN == "^v[1-9][0-9]{0,3}$"
    assert VERSION_PATTERN in checks["ck_repo_consents_version_looks_like_a_version"]
    assert f"consent_text_version ~ '{VERSION_PATTERN}'" in migration
    # The longest version the pattern allows ("v9999") fits its column.
    assert version_column.length == 8
    # The reasons.
    assert REVOKE_REASONS == (
        "user",
        "superseded",
        "repository_removed",
        "repository_moved",
        "installation_ended",
        "installation_suspended",
    )
    listed = ", ".join(f"'{reason}'" for reason in REVOKE_REASONS)
    reasons = " ".join(checks["ck_repo_consents_revoke_reason_known"].split())
    assert f"revoke_reason IN ({listed})" in reasons
    after = reasons_migration[reasons_migration.index("_AFTER = (") :]
    after = after[: after.index(")\n") + 1]
    assert [part for part in after.split("'")[1::2]] == list(REVOKE_REASONS)
    assert reason_column.length is not None
    assert max(len(reason) for reason in REVOKE_REASONS) <= reason_column.length


# --- Consent enables nothing by itself ------------------------------------------------


def test_one_module_talks_to_openai_and_only_the_client_uses_it() -> None:
    """Consent is one of four safeguards, with the budget guards, redaction and the
    deletion after 30 days. All four exist. So the SDK may be there, but in one file,
    and every call goes through the client that asks the first three."""

    def users(module: str) -> list[str]:
        found = []
        for path in SOURCE_DIR.rglob("*.py"):
            names: list[str] = []
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    names += [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names.append(node.module)
            if any(n == module or n.startswith(f"{module}.") for n in names):
                found.append(path.relative_to(SOURCE_DIR).as_posix())
        return sorted(found)

    assert users("openai") == ["llm/openai_provider.py"]
    # It is built in the two workers that may ask a model, and there it is handed to
    # the client.
    assert users("app.llm.openai_provider") == [
        "jobs/review_worker.py",
        "jobs/sandbox_worker.py",
    ]


def test_what_quotes_code_is_deleted_after_30_days() -> None:
    assert timedelta(days=30) == KEEP_CODE


def test_real_openai_calls_stay_switched_off_by_default(
    make_settings: SettingsFactory,
) -> None:
    assert make_settings().openai_live is False
    assert Settings.model_fields["openai_live"].default is False
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "OPENAI_LIVE=false" in example
    assert "OPENAI_LIVE=true" not in example
