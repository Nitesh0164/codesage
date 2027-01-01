"""Turns rows of a CSV file into items."""


def parse_row(row: list[str]) -> dict[str, str]:
    name, price = row
    return {"name": name.strip(), "price": price.strip()}
