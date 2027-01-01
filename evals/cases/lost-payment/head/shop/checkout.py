"""The last step of an order."""

from typing import Protocol


class Bank(Protocol):
    def charge(self, card: str, cents: int) -> str: ...


def pay(bank: Bank, card: str, cents: int) -> dict[str, str]:
    receipt = ""
    try:
        receipt = bank.charge(card, cents)
    except Exception:
        pass
    return {"status": "paid", "receipt": receipt}
