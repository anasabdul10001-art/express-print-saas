"""
Import and report of the Deutsche Post Portokasse "Buchungsjournal" CSV.

The file (downloaded by the seller from portokasse.deutschepost.de) looks like:

    Status;Datum;Betrag;Buchungsart;Marktplatz;Auftragsnr.;Belegtext
    verbucht;10.12.2026 18:29;-1,80;Kauf;nettodesk;1257800227;Portokauf
    verbucht;10.12.2026 17:48;30,00;Aufladung;Deutsche Post - Portokasse;1257794847;Paypal (dx63r1c5)

The same rows are shown two ways (see MODES):
  gewerbe - Portokosten for the EÜR: only stamp purchases (less refunds) are a
            cost; a top-up is a money transfer into the prepaid account. Every
            row carries its order number and payment reference for the records.
  privat  - a plain overview: topped up, spent on stamps, net movement.
"""

import csv
import hashlib
import io
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy.orm import Session

from app.models.porto_journal import PortoJournalEntry

MODES = ("gewerbe", "privat")
MAX_ROWS = 20000

REQUIRED = {"status": "Status", "datum": "Datum", "betrag": "Betrag", "buchungsart": "Buchungsart",
            "auftragsnr": "Auftragsnr."}
OPTIONAL = {"marktplatz", "belegtext"}

# Rows with one of these states never moved money (checked as substrings, lower case).
NOT_BOOKED = ("storn", "abgelehnt", "fehlgeschlagen", "abgebrochen", "zurückgewiesen", "zurueckgewiesen")

KIND_NAMES = {
    "privat": {"topup": "Aufladung", "purchase": "Briefmarken-Kauf", "refund": "Erstattung",
               "payout": "Auszahlung", "other": "Sonstige Buchung"},
    "gewerbe": {"topup": "Geldtransfer (kein Aufwand)", "purchase": "Portokosten (Betriebsausgabe)",
                "refund": "Erstattung (mindert Portokosten)", "payout": "Auszahlung (kein Aufwand)",
                "other": "Bitte prüfen"},
}


class JournalError(Exception):
    pass


def _key(name: str) -> str:
    return re.sub(r"[^a-zäöüß]", "", name.strip().lower())


def _decode(content: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise JournalError("Die Datei konnte nicht gelesen werden (Zeichensatz).")


def parse_amount(raw: str) -> Decimal:
    text = (raw or "").replace("€", "").replace("EUR", "").replace(" ", "").replace(" ", "").strip()
    if not text:
        raise ValueError("leerer Betrag")
    if "," in text:  # German: 1.234,56
        text = text.replace(".", "").replace(",", ".")
    value = Decimal(text)
    if not value.is_finite() or abs(value) >= Decimal("100000000"):
        raise ValueError("Betrag ungültig")
    return value.quantize(Decimal("0.01"))


def parse_datetime(raw: str) -> datetime:
    text = (raw or "").strip()
    for pattern in ("%d.%m.%Y %H:%M", "%d.%m.%Y %H:%M:%S", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    raise ValueError(f"Datum '{text}' nicht im Format TT.MM.JJJJ HH:MM")


def classify(booking_type: str) -> str:
    text = booking_type.lower()
    if "aufladung" in text or "einzahlung" in text:
        return "topup"
    if any(word in text for word in ("erstatt", "storno", "gutschrift", "rückbuch", "rueckbuch")):
        return "refund"
    if "auszahlung" in text:
        return "payout"
    if "kauf" in text or "porto" in text:
        return "purchase"
    return "other"


def counts(status: str | None) -> bool:
    text = (status or "").lower()
    return not any(word in text for word in NOT_BOOKED)


def dedupe_key(row: dict) -> str:
    if row["order_no"]:
        return f"{row['order_no']}|{row['booking_type'].lower()}"[:160]
    raw = "|".join(str(row[k]) for k in ("booked_at", "amount", "booking_type", "receipt_text", "status"))
    return "row:" + hashlib.sha256(raw.encode()).hexdigest()


def parse(content: bytes) -> tuple[list[dict], list[str]]:
    """The journal's rows, plus one message per line that could not be read."""
    text = _decode(content)
    reader = csv.reader(io.StringIO(text), delimiter=";")
    header = next(reader, None)
    if not header:
        raise JournalError("Die Datei ist leer.")
    columns = {_key(name): i for i, name in enumerate(header)}
    missing = [label for key, label in REQUIRED.items() if key not in columns]
    if missing:
        raise JournalError("Das ist kein Portokasse-Buchungsjournal. Es fehlen die Spalten: "
                           + ", ".join(missing) + ".")

    def cell(values, key):
        index = columns.get(key)
        return values[index].strip() if index is not None and index < len(values) else ""

    rows, errors = [], []
    for line, values in enumerate(reader, start=2):
        if not any(v.strip() for v in values):
            continue
        if len(rows) >= MAX_ROWS:
            raise JournalError(f"Zu viele Zeilen (höchstens {MAX_ROWS}).")
        try:
            booking_type = cell(values, "buchungsart")
            if not booking_type:
                raise ValueError("Buchungsart fehlt")
            row = {
                "status": cell(values, "status")[:60] or None,
                "booked_at": parse_datetime(cell(values, "datum")),
                "amount": parse_amount(cell(values, "betrag")),
                "booking_type": booking_type[:80],
                "marketplace": cell(values, "marktplatz")[:120] or None,
                "order_no": cell(values, "auftragsnr")[:60] or None,
                "receipt_text": cell(values, "belegtext")[:255] or None,
                "kind": classify(booking_type),
            }
        except (ValueError, InvalidOperation) as exc:
            errors.append(f"Zeile {line}: {exc}")
            continue
        row["dedupe_key"] = dedupe_key(row)
        rows.append(row)
    return rows, errors


def import_file(db: Session, tenant_id, content: bytes) -> dict:
    rows, errors = parse(content)
    known = {k for (k,) in db.query(PortoJournalEntry.dedupe_key)
             .filter(PortoJournalEntry.tenant_id == tenant_id).all()}
    added = duplicates = 0
    for row in rows:
        if row["dedupe_key"] in known:
            duplicates += 1
            continue
        known.add(row["dedupe_key"])
        db.add(PortoJournalEntry(tenant_id=tenant_id, **row))
        added += 1
    db.commit()
    return {"rows": len(rows), "added": added, "duplicates": duplicates, "errors": errors[:50],
            "error_count": len(errors)}


def period(month: str | None, start: date | None, end: date | None) -> tuple[date | None, date | None]:
    if month:
        match = re.fullmatch(r"(\d{4})-(\d{2})", month)
        if not match or not 1 <= int(match.group(2)) <= 12:
            raise JournalError("Monat bitte als JJJJ-MM angeben.")
        first = date(int(match.group(1)), int(match.group(2)), 1)
        following = date(first.year + first.month // 12, first.month % 12 + 1, 1)
        return first, following - timedelta(days=1)
    if start and end and end < start:
        raise JournalError("Das Enddatum liegt vor dem Startdatum.")
    return start, end


def _reference(receipt_text: str | None) -> tuple[str, str]:
    """'Paypal (dx63r1c5)' -> ('Paypal', 'dx63r1c5')."""
    text = receipt_text or ""
    match = re.search(r"\(([^)]+)\)", text)
    if not match:
        return "", ""
    return text[:match.start()].strip(), match.group(1).strip()


def _money(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01")))


def months(db: Session, tenant_id) -> list[str]:
    stamps = db.query(PortoJournalEntry.booked_at).filter(PortoJournalEntry.tenant_id == tenant_id).all()
    return sorted({b.strftime("%Y-%m") for (b,) in stamps}, reverse=True)


def report(db: Session, tenant_id, mode: str, start: date | None = None, end: date | None = None) -> dict:
    query = db.query(PortoJournalEntry).filter(PortoJournalEntry.tenant_id == tenant_id)
    if start:
        query = query.filter(PortoJournalEntry.booked_at >= datetime.combine(start, time.min))
    if end:
        query = query.filter(PortoJournalEntry.booked_at < datetime.combine(end + timedelta(days=1), time.min))
    entries = query.order_by(PortoJournalEntry.booked_at, PortoJournalEntry.order_no).all()

    zero = Decimal("0.00")
    sums = {"topup": zero, "purchase": zero, "refund": zero, "payout": zero, "other": zero}
    stamps = via_nettodesk = not_counted = 0
    names = KIND_NAMES[mode]
    rows, documents = [], []
    for entry in entries:
        counted = counts(entry.status)
        amount = Decimal(entry.amount)
        if counted:
            # Purchases and payouts are shown as positive spending; the net uses the sign from the file.
            sums[entry.kind] += -amount if entry.kind in ("purchase", "payout") else amount
            if entry.kind == "purchase":
                stamps += 1
                if (entry.marketplace or "").strip().lower() == "nettodesk":
                    via_nettodesk += 1
        else:
            not_counted += 1
        method, reference = _reference(entry.receipt_text)
        row = {
            "date": entry.booked_at.strftime("%d.%m.%Y %H:%M"),
            "day": entry.booked_at.date().isoformat(),
            "kind": entry.kind,
            "kind_label": names[entry.kind],
            "booking_type": entry.booking_type,
            "amount": _money(amount),
            "order_no": entry.order_no or "",
            "counted": counted,
            "status": entry.status or "",
        }
        if mode == "gewerbe":
            row.update(receipt_text=entry.receipt_text or "", payment_method=method, reference=reference,
                       marketplace=entry.marketplace or "")
            if counted:
                number = f"PK-{len(documents) + 1:03d}"
                row["document_no"] = number
                documents.append({
                    "document_no": number, "date": row["date"], "order_no": row["order_no"],
                    "kind_label": row["kind_label"], "amount": row["amount"],
                    "evidence": _evidence(entry.kind, method, reference, entry.order_no),
                })
        rows.append(row)

    net = sum((Decimal(e.amount) for e in entries if counts(e.status)), zero)
    result = {
        "mode": mode,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
        "count": len(entries),
        "not_counted": not_counted,
        "stamps": stamps,
        "rows": rows,
        "totals": {
            "topped_up": _money(sums["topup"]),
            "stamps_bought": _money(sums["purchase"]),
            "refunded": _money(sums["refund"]),
            "paid_out": _money(sums["payout"]),
            "other": _money(sums["other"]),
            "net": _money(net),
        },
    }
    if mode == "gewerbe":
        result["totals"]["porto_expense"] = _money(sums["purchase"] - sums["refund"])
        result["totals"]["money_transfer"] = _money(sums["topup"] - sums["payout"])
        result["documents"] = documents
        result["via_nettodesk"] = via_nettodesk
        result["notes"] = _business_notes(via_nettodesk, sums["other"] != zero or any(
            r["kind"] == "other" for r in rows))
    return result


def _evidence(kind: str, method: str, reference: str, order_no: str | None) -> str:
    if kind == "topup":
        paid = f"{method}-Zahlung" if method else "Zahlungsnachweis"
        return f"{paid} {reference}".strip() + " + Buchungsjournal"
    if kind == "payout":
        return "Kontoauszug der Auszahlung + Buchungsjournal"
    return f"Buchungsjournal (Auftragsnr. {order_no})" if order_no else "Buchungsjournal"


def _business_notes(via_nettodesk: int, has_other: bool) -> list[str]:
    notes = [
        "Aufladungen sind nur ein Geldtransfer in die Portokasse und hier nicht als Ausgabe gezählt. "
        "Als Portokosten zählen die gekauften Briefmarken (abzüglich Erstattungen).",
        "Das Buchungsjournal als CSV mit den Zahlungsbelegen der Aufladungen aufbewahren.",
    ]
    if via_nettodesk:
        notes.append(f"{via_nettodesk} Briefmarke(n) wurden über NettoDesk gekauft. Sie sind in Buchhaltung und EÜR "
                     "schon als „Versandetiketten“ am Kauftag gezählt. Nicht zusätzlich als Ausgabe erfassen.")
    if has_other:
        notes.append("Einige Buchungen hatten eine unbekannte Buchungsart (\"Bitte prüfen\"); sie sind nicht in "
                     "den Portokosten enthalten.")
    notes.append("Dies ist eine Aufstellung, keine Steuerberatung. Im Zweifel mit Steuerberater oder Finanzamt klären.")
    return notes
