"""Removes entries that come twice."""


def unique(entries: list[str]) -> list[str]:
    return list(dict.fromkeys(entries))
