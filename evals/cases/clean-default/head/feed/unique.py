"""Removes entries that come twice."""


def unique(entries: list[str], seen: set[str] | None = None) -> list[str]:
    """`seen`: entries of earlier calls. New ones are added to it."""
    known = set() if seen is None else seen
    result = []
    for entry in entries:
        if entry not in known:
            known.add(entry)
            result.append(entry)
    return result
