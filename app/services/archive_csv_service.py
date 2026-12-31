"""Standalone invoice-archive CSV for GET /expenses/archive/export.csv.

The accountant CSV (rechnungen.csv) used to exist only inside the ZIP
export. This builds the same CSV alone -- same columns, delimiter and
BOM as invoice_archive_service, same kind/month/category/q filters via
invoice_archive_service.collect_rows -- with spreadsheet formula
injection guarded. No document is decrypted for the CSV-only export.
"""

import csv
import io
import re

HEADER = ["Art", "Datum", "Lieferant", "Rechnungsnummer", "Beschreibung",
          "Kategorie", "Betrag (€)", "MwSt (€)", "Datei"]
KINDS = ("all", "purchase", "sales")

# A plain German-formatted amount ("-12,50") is a number, not a formula:
# guarding it would turn it into text in the spreadsheet.
_AMOUNT = re.compile(r"^-?\d+(,\d+)?$")


def safe_cell(text) -> str:
    """Neutralise spreadsheet formula injection (=, +, -, @, tab, CR)."""
    s = "" if text is None else str(text)
    if _AMOUNT.match(s):
        return s
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def build_csv(rows) -> bytes:
    """rows: iterable of 9-cell sequences in HEADER order (already
    filtered by kind/month/category/q exactly like the ZIP export)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(HEADER)
    for row in rows:
        cells = list(row)
        if len(cells) != len(HEADER):
            raise ValueError(f"CSV row needs {len(HEADER)} cells, got {len(cells)}")
        writer.writerow([safe_cell(c) if isinstance(c, str) else c for c in cells])
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def filename(kind: str) -> str:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    return {"all": "rechnungsarchiv.csv", "purchase": "einkaufsrechnungen.csv",
            "sales": "verkaufsrechnungen.csv"}[kind]
