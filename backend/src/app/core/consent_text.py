"""The text a repository administrator accepts before reviews are enabled.

Consent means: somebody agreed to a specific text. So the text is part of
the record, and three rules follow:

- **A text never changes.** Every version that was ever shown stays in
  ``CONSENT_TEXTS``, word for word. A test compares each one with a copy
  kept beside the tests (``backend/tests/golden/``), so an edit to an
  existing version fails the test suite and shows which words changed.
- **A change is a new version.** What CodeSage does with code changes ->
  the text changes -> a new entry here -> ``CONSENT_TEXT_VERSION`` names it
  -> every consent given for an older version stops counting at once
  (``app.repositories.consents.active_consents`` compares the version).
- **Versions only move forward.** A new version also has to be activated
  (``app.services.consent_activation``), and after that no older one ever
  counts again. To go back to an older wording, publish it as a new version.
- **The text is code, not data.** It is reviewed like code and cannot be
  edited at runtime, by anybody.

The text has no placeholders. The dashboard shows the repository's name
next to it; one version is one exact text for everybody.

This module imports nothing from the rest of the app: the settings import
it to check ``CONSENT_TEXT_VERSION`` at start-up.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

# "v1", "v2", ... The database has the same rule as a CHECK constraint.
VERSION_PATTERN = r"^v[1-9][0-9]{0,3}$"
_VERSION = re.compile(VERSION_PATTERN)


@dataclass(frozen=True)
class ConsentText:
    version: str
    title: str
    # Plain text. Paragraphs are separated by an empty line; a line that
    # starts with "- " is a list item.
    body: str

    @property
    def shown(self) -> str:
        """Exactly what an administrator reads: title, empty line, body."""
        return f"{self.title}\n\n{self.body}"


def _text(*paragraphs: str) -> str:
    """Paragraphs joined by one empty line."""
    return "\n\n".join(paragraphs)


def _items(*items: str) -> str:
    """A list: one "- " line per item."""
    return "\n".join(f"- {item}" for item in items)


_V1 = ConsentText(
    version="v1",
    title="Allow AI reviews for this repository",
    body=_text(
        "Reviews are off for this repository until an administrator of the "
        "repository enables them here.",
        "If you enable reviews, CodeSage does the following for every pull "
        "request in this repository:",
        _items(
            "It sends the changed lines of code to OpenAI's API, together "
            "with surrounding code: up to 60 lines around each change, and "
            "further short excerpts of files in the repository when the "
            "review needs them. An AI model at OpenAI reads this code to "
            "write the review. CodeSage does not send the whole repository.",
            "Before sending, it tries to find secrets (keys, tokens, "
            "passwords) and replaces what it finds with a placeholder. Files "
            "such as .env, *.pem and *.key are never read or sent.",
            "It posts the review as comments and a check on the pull "
            "request, visible to everyone who can see the pull request.",
            "It stores its findings with at most 5 lines of your code each, "
            "and the tests it generates. Stored code is deleted after 30 days.",
        ),
        "Secret detection is not guaranteed. It is automatic and it can miss "
        "a secret. A secret that is missed is sent to OpenAI together with "
        "the code around it. Do not enable reviews for a repository whose "
        "code may contain secrets you cannot afford to expose.",
        "OpenAI processes the code under its own API terms, which CodeSage "
        "does not control.",
        "You can withdraw this consent at any time in the dashboard. From "
        "that moment on, CodeSage sends no more code from this repository to "
        "OpenAI. Withdrawal does not undo what happened before: code that "
        "was already sent to OpenAI cannot be recalled or deleted by "
        "CodeSage.",
        "If this text changes, reviews stop until an administrator has "
        "accepted the new text. Consent also ends when the repository is "
        "removed from CodeSage or transferred to another owner, and when the "
        "CodeSage app is suspended or uninstalled. It is not restored "
        "automatically; an administrator has to give it again.",
        "By enabling reviews you confirm that you are an administrator of "
        "this repository and that you are allowed to share its code in this "
        "way.",
    ),
)

# Every version that was ever shown. Add; never edit, never remove.
CONSENT_TEXTS: Mapping[str, ConsentText] = MappingProxyType({_V1.version: _V1})

# What a new installation of CodeSage shows unless the settings say otherwise.
LATEST_VERSION = _V1.version


def is_known_version(version: object) -> bool:
    return (
        isinstance(version, str)
        and _VERSION.fullmatch(version) is not None
        and version in CONSENT_TEXTS
    )


def version_number(version: object) -> int | None:
    """2 for "v2"; None for anything that is not a version. Versions are
    ordered by this number, not as text ("v10" comes after "v9")."""
    if not isinstance(version, str) or _VERSION.fullmatch(version) is None:
        return None
    return int(version[1:])


def text_for(version: str) -> ConsentText:
    """The text of this version. ``ValueError`` if there is none."""
    if not is_known_version(version):
        raise ValueError("no consent text is registered under this version")
    return CONSENT_TEXTS[version]
