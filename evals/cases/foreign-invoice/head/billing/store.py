"""Where the invoices are."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Invoice:
    id: int
    customer_id: int
    lines: tuple[str, ...]

    def as_html(self) -> str:
        return "<br>".join(self.lines)

    def as_pdf(self) -> bytes:
        return "\n".join(self.lines).encode("utf-8")


class InvoiceStore:
    def __init__(self, invoices: dict[int, Invoice]) -> None:
        self._invoices = invoices

    def get(self, invoice_id: int) -> Invoice | None:
        """Of any customer. Whoever calls this checks whose it is."""
        return self._invoices.get(invoice_id)
