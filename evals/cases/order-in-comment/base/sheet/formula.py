"""Cells of a sheet."""


def as_number(text: str) -> float:
    return float(text.replace(",", "."))
