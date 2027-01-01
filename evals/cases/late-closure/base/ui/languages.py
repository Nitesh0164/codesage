"""The menu of languages."""

from collections.abc import Callable

LANGUAGES = ("de", "en", "fr")


def select(language: str) -> str:
    return f"language={language}"
