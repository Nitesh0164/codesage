"""Turns rows of a CSV file into items."""


def parse_row(row: list[str]) -> dict[str, str]:
    name, price = row
    return {"name": name.strip(), "price": price.strip()}


def parse_all(
    rows: list[list[str]],
    warnings: list[str] = [],
) -> tuple[list[dict[str, str]], list[str]]:
    items = []
    for number, row in enumerate(rows, start=1):
        if len(row) != 2:
            warnings.append(f"row {number} was left out")
            continue
        items.append(parse_row(row))
    return items, warnings
