"""Browser printing: the label that already exists, as a PDF the seller prints
from the browser's own print dialog - no program to install.

Nothing here buys postage or changes an order. It only reads the label PDF
NettoDesk already holds (a print job's file, or a bought Internetmarke) and
fits it to the paper the seller picked, keeping the aspect ratio.
"""

import base64
import io
import logging

from pypdf import PdfReader, PdfWriter
from sqlalchemy.orm import Session

from app.models.internetmarke import InternetmarkeAccount, InternetmarkePurchase
from app.models.order import Order
from app.models.print_job import PrintJob
from app.services import label_paper_service

log = logging.getLogger("browser_print")

# "original" keeps the file's own page size; the others fit the label onto
# that paper, centred and undistorted.
PAPERS: dict[str, tuple[float, float] | None] = {
    "original": None,
    "100x150": (100, 150),
    "100x200": (100, 200),
    "a6": (105, 148),
    "a4": (210, 297),
}


class NoLabel(Exception):
    """The order has no stored label to print."""


def _stamp_label(db: Session, purchase: InternetmarkePurchase, order: Order) -> bytes:
    """A bought stamp as it goes to paper: address added when it was bought
    without one. Raises NoLabel rather than print a stamp with no address."""
    if purchase.layout != "FRANKING_ZONE":
        return purchase.label_pdf
    account = (
        db.query(InternetmarkeAccount)
        .filter(InternetmarkeAccount.tenant_id == purchase.tenant_id)
        .first()
    )
    lines = [order.recipient_name, order.recipient_street1,
             " ".join(p for p in (order.recipient_zip, order.recipient_city) if p)]
    lines = [line.strip() for line in lines if line and line.strip()]
    if account is None or len(lines) < 3 or not all(
            label_paper_service.printable_in_label(line) for line in lines):
        raise NoLabel("Für diese Bestellung kann NettoDesk die Adresse nicht neben die Marke drucken.")
    sender = f"{account.sender_name}, {account.sender_street}, {account.sender_zip} {account.sender_city}"
    try:
        return label_paper_service.add_address(purchase.label_pdf, sender, lines)
    except Exception as exc:  # noqa: BLE001 - never hand out the stamp without its address
        log.warning("address could not be added to purchase %s", purchase.id, exc_info=True)
        raise NoLabel("Die Adresse konnte nicht neben die Marke gedruckt werden.") from exc


def label_for_order(db: Session, tenant_id, order: Order) -> bytes:
    """The newest stored label for this order, or NoLabel. Tenant-scoped by
    the caller having loaded the order for this tenant; the queries repeat
    the tenant filter so a label can never cross accounts."""
    job = (
        db.query(PrintJob)
        .filter(PrintJob.order_id == order.id, PrintJob.tenant_id == tenant_id,
                PrintJob.label_pdf_data.isnot(None))
        .order_by(PrintJob.created_at.desc())
        .first()
    )
    if job is not None:
        return job.label_pdf_data
    purchase = (
        db.query(InternetmarkePurchase)
        .filter(InternetmarkePurchase.order_id == order.id,
                InternetmarkePurchase.tenant_id == tenant_id,
                InternetmarkePurchase.status == "BOUGHT",
                InternetmarkePurchase.label_pdf.isnot(None))
        .order_by(InternetmarkePurchase.created_at.desc())
        .first()
    )
    if purchase is not None:
        return _stamp_label(db, purchase, order)
    raise NoLabel("Für diese Bestellung gibt es noch kein Etikett. "
                  "Erst ein Etikett erstellen oder hochladen, dann hier drucken.")


def order_ids_with_label(db: Session, tenant_id, order_ids: list) -> set:
    """Which of these orders already have a printable label (for the button)."""
    if not order_ids:
        return set()
    from_jobs = {row[0] for row in db.query(PrintJob.order_id).filter(
        PrintJob.tenant_id == tenant_id, PrintJob.order_id.in_(order_ids),
        PrintJob.label_pdf_data.isnot(None)).all()}
    from_stamps = {row[0] for row in db.query(InternetmarkePurchase.order_id).filter(
        InternetmarkePurchase.tenant_id == tenant_id,
        InternetmarkePurchase.order_id.in_(order_ids),
        InternetmarkePurchase.status == "BOUGHT",
        InternetmarkePurchase.label_pdf.isnot(None)).all()}
    return from_jobs | from_stamps


def fit(pdf: bytes, paper: str) -> bytes:
    size = PAPERS[paper]
    if size is None:
        return pdf
    return label_paper_service.fit_pdf(pdf, size)


def merge(pdfs: list[bytes]) -> bytes:
    """One PDF, one label per page, in the order given."""
    writer = PdfWriter()
    for pdf in pdfs:
        for page in PdfReader(io.BytesIO(pdf)).pages:
            writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def png_payload(pdf: bytes) -> dict:
    """Fitted label PDF as print-ready pictures for the browser dialog.

    Returns the exact page size in mm (from the fitted PDF, so "original"
    keeps the label's own size) plus one base64 PNG per page. The orders
    page puts each picture on an exact-size @page and prints once the
    images have loaded, so the preview always shows the label data.
    """
    page = PdfReader(io.BytesIO(pdf)).pages[0]
    width_mm = round(float(page.mediabox.width) * 25.4 / 72, 2)
    height_mm = round(float(page.mediabox.height) * 25.4 / 72, 2)
    return {
        "width_mm": width_mm,
        "height_mm": height_mm,
        "images": [base64.b64encode(png).decode()
                   for png in label_paper_service.render_png_pages(pdf)],
    }
