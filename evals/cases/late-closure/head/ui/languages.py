"""The menu of languages."""

from collections.abc import Callable

LANGUAGES = ("de", "en", "fr")


def select(language: str) -> str:
    return f"language={language}"


def handlers() -> dict[str, Callable[[], str]]:
    result = {}
    for language in LANGUAGES:
        result[language] = lambda: select(language)
    return result
