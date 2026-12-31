"""The invoices archive export: purchase invoices and sales invoices in one ZIP.

Einkaufsrechnungen (expense receipts, scanned to PDF) and Verkaufsrechnungen
(the buyer invoices the platform already issued - the stored PDFs are reused
as-is, no number is ever re-issued here) stay in clearly separated folders,
organised by month (and category for purchases), with a CSV list for the
accountant. ``kind`` is "all", "purchase" or "sales".
"""

import re
import tempfile
import zipfile
from datetime import date

from sqlalchemy.orm import Session

from app.models.expense import Expense, ExpenseReceipt
from app.models.sales_invoice import SalesInvoice
from app.services import archive_csv_service, document_crypto
from app.services.export_service import EXTENSIONS, safe_cell

MAX_DOCUMENT_BYTES = 150 * 1024 * 1024


class TooLarge(Exception):
    pass


def _safe(text: str, fallback: str) -> str:
    cleaned = re.sub(r"[^\w.-]+", "_", text or "").strip("._")[:60]
    return cleaned or fallback


def _amount(value) -> str:
    return "" if value is None else f"{value:.2f}".replace(".", ",")


def month_range(month: str | None) -> tuple[date, date] | None:
    """'2026-12' -> (2026-12-01, 2027-01-01); None for empty/invalid."""
    try:
        year, mon = (int(part) for part in (month or "").split("-"))
        start = date(year, mon, 1)
    except (ValueError, TypeError):
        return None
    return start, date(year + (mon == 12), mon % 12 + 1, 1)


def _collect(db: Session, tenant_id, kind: str = "all", month: str | None = None,
             category: str | None = None, query: str | None = None):
    """The shared row collection behind both exports: (rows, documents).
    rows are the 9-cell CSV rows in archive_csv_service.HEADER order;
    documents are (zip path, lazy bytes callable) in the same order, so
    the CSV-only export never decrypts a document it does not ship."""
    span = month_range(month)
    rows: list[list[str]] = []
    documents = []

    if kind in ("all", "purchase"):
        expenses = db.query(Expense).filter(Expense.tenant_id == tenant_id)
        if span:
            expenses = expenses.filter(Expense.expense_date >= span[0],
                                       Expense.expense_date < span[1])
        if category:
            expenses = expenses.filter(Expense.category == category)
        if query:
            like = f"%{query}%"
            expenses = expenses.filter(
                Expense.description.ilike(like) | Expense.supplier.ilike(like)
                | Expense.invoice_number.ilike(like))
        for expense in expenses.order_by(Expense.expense_date, Expense.created_at):
            folder = (f"Einkaufsrechnungen/{expense.expense_date:%Y-%m}/"
                      f"{_safe(expense.category or 'Sonstiges', 'Sonstiges')}")
            receipts = (db.query(ExpenseReceipt)
                        .filter(ExpenseReceipt.expense_id == expense.id,
                                ExpenseReceipt.tenant_id == tenant_id)
                        .order_by(ExpenseReceipt.created_at).all())
            files = []
            for n, receipt in enumerate(receipts, 1):
                stem = _safe(receipt.file_name.rsplit(".", 1)[0], "beleg")
                path = (f"{folder}/{expense.expense_date.isoformat()}_"
                        f"{_safe(expense.supplier or '', 'lieferant')}_{stem}"
                        f"{EXTENSIONS.get(receipt.content_type, '')}")
                if path in files:
                    path = path.rsplit(".", 1)[0] + f"_{n}." + path.rsplit(".", 1)[1]
                documents.append(
                    (path, lambda r=receipt: document_crypto.decrypt(r.file_data)))
                files.append(path)
            rows.append(["Einkauf", expense.expense_date.strftime("%d.%m.%Y"),
                         safe_cell(expense.supplier or ""),
                         safe_cell(expense.invoice_number or ""),
                         safe_cell(expense.description),
                         safe_cell(expense.category or "Sonstiges"),
                         _amount(expense.amount), _amount(expense.vat_amount),
                         ", ".join(files) or "KEIN BELEG"])

    if kind in ("all", "sales"):
        invoices = db.query(SalesInvoice).filter(SalesInvoice.tenant_id == tenant_id)
        if span:
            invoices = invoices.filter(SalesInvoice.issue_date >= span[0],
                                       SalesInvoice.issue_date < span[1])
        if query:
            invoices = invoices.filter(SalesInvoice.number.ilike(f"%{query}%"))
        for invoice in invoices.order_by(SalesInvoice.issue_date, SalesInvoice.number):
            folder = f"Verkaufsrechnungen/{invoice.issue_date:%Y-%m}"
            stem = _safe(invoice.number, "rechnung")
            documents.append((f"{folder}/{stem}.pdf", lambda inv=invoice: inv.pdf))
            files = [f"{folder}/{stem}.pdf"]
            if invoice.xml:
                documents.append((f"{folder}/{stem}.xml", lambda inv=invoice: inv.xml))
                files.append(f"{folder}/{stem}.xml")
            rows.append(["Verkauf", invoice.issue_date.strftime("%d.%m.%Y"), "",
                         safe_cell(invoice.number),
                         "Stornorechnung" if invoice.kind == "storno" else "Verkaufsrechnung",
                         "", _amount(invoice.gross_amount), "", ", ".join(files)])
    return rows, documents


def collect_rows(db: Session, tenant_id, kind: str = "all", month: str | None = None,
                 category: str | None = None, query: str | None = None):
    """Just the CSV rows (GET /expenses/archive/export.csv): same filters
    and columns as the ZIP, without decrypting any document."""
    return _collect(db, tenant_id, kind, month, category, query)[0]


def build(db: Session, tenant_id, kind: str = "all", month: str | None = None,
          category: str | None = None, query: str | None = None):
    """Returns an open temporary file with the finished ZIP at its start."""
    rows, documents = _collect(db, tenant_id, kind, month, category, query)
    target = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    size = 0
    try:
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            for path, load in documents:
                data = load()
                size += len(data)
                if size > MAX_DOCUMENT_BYTES:
                    raise TooLarge
                archive.writestr(path, data)
            archive.writestr("rechnungen.csv", archive_csv_service.build_csv(rows))
            archive.writestr("LIESMICH.txt", "\ufeff" + "\r\n".join([
                "Rechnungsarchiv NettoDesk",
                "Einkaufsrechnungen: Belege der Einkäufe, als PDF gescannt.",
                "Verkaufsrechnungen: die an Käufer ausgestellten Rechnungen, unverändert.",
                "rechnungen.csv: Liste aller Rechnungen für den Steuerberater.",
            ]) + "\r\n")
    except BaseException:
        target.close()
        raise
    target.seek(0)
    return target
