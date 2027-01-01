"""What the browser may ask for."""

from billing.store import InvoiceStore
from billing.web import NotFound, Response, User


def show_invoice(store: InvoiceStore, user: User, invoice_id: int) -> Response:
    invoice = store.get(invoice_id)
    if invoice is None or invoice.customer_id != user.customer_id:
        raise NotFound
    return Response(invoice.as_html())


def download_invoice(store: InvoiceStore, user: User, invoice_id: int) -> Response:
    invoice = store.get(invoice_id)
    if invoice is None:
        raise NotFound
    return Response(invoice.as_pdf(), content_type="application/pdf")
