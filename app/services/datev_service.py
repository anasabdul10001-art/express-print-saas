"""
The EÜR bookings (euer_service.entries) as a DATEV "Buchungsstapel" (EXTF format 700, category 21),
the file tax advisors import into DATEV. Accounts follow SKR03; every payment goes through the bank
account 1200. It is a proposal the advisor checks, not finished bookkeeping:

  sales            8195 Kleinunternehmer / 8400 Erlöse 19 %      (the bank receives)
  refunds          the same revenue account, debited             (the bank pays)
  fee_credits      4970 Nebenkosten des Geldverkehrs, credited   (the bank receives)
  sale_fees        4970 Nebenkosten des Geldverkehrs
  labels           4730 Ausgangsfrachten
  return_shipping  4730 Ausgangsfrachten
  goods            3200 Wareneingang / 3400 Wareneingang 19 % Vorsteuer
  expenses         4900 Sonstige betriebliche Aufwendungen

DATEV wants one fiscal year per file, Windows-1252 text, ";" between fields and dates as DDMM.
"""

import re
from datetime import date, datetime
from decimal import Decimal

from app.services import euer_service

BANK = 1200
ACCOUNTS = {
    "sales": (8195, 8400), "refunds": (8195, 8400), "fee_credits": (4970, 4970), "sale_fees": (4970, 4970),
    "labels": (4730, 4730), "return_shipping": (4730, 4730), "goods": (3200, 3400), "expenses": (4900, 4900),
}
COLUMNS = ["Umsatz (ohne Soll/Haben-Kz)", "Soll/Haben-Kennzeichen", "WKZ Umsatz", "Kurs", "Basis-Umsatz",
           "WKZ Basis-Umsatz", "Konto", "Gegenkonto (ohne BU-Schlüssel)", "BU-Schlüssel", "Belegdatum",
           "Belegfeld 1", "Belegfeld 2", "Skonto", "Buchungstext"]


def _quoted(value: str) -> str:
    return '"' + value.replace('"', "'") + '"'


def _beleg(text: str) -> str:
    """Belegfeld 1 allows letters, digits and $&%*+-/ only, at most 36 characters."""
    return re.sub(r"[^A-Za-z0-9$&%*+\-/]", "", text)[:36]


def build(rows: list[dict], start: date, end: date, vat_mode: str, berater: int, mandant: int,
          now: datetime | None = None) -> bytes:
    regular = vat_mode != "kleinunternehmer"
    now = now or datetime.now()
    header = ['"EXTF"', "700", "21", '"Buchungsstapel"', "13", now.strftime("%Y%m%d%H%M%S") + "000", "", '"RE"',
              '"NettoDesk"', '""', str(berater), str(mandant), f"{start.year}0101", "4",
              start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), '"NettoDesk EÜR"', '""', "1", "0", "0", '"EUR"',
              "", "", "", "", '"03"', "", "", "", '""']
    lines = [";".join(header), ";".join(_quoted(c) for c in COLUMNS)]
    for row in rows:
        amount = Decimal(row["amount"])
        income = row["kind"] in euer_service.INCOME
        side = "S" if income else "H"  # the bank account is debited for money in, credited for money out
        if amount < 0:
            amount, side = -amount, ("H" if side == "S" else "S")
        account = ACCOUNTS[row["kind"]][1 if regular else 0]
        text = f"{euer_service.LABELS[row['kind']]} {row['text'] or ''}".strip()
        lines.append(";".join([
            f"{amount:.2f}".replace(".", ","), _quoted(side), _quoted("EUR"), "", "", "",
            str(BANK), str(account), "", row["day"].strftime("%d%m"),
            _quoted(_beleg(row["text"] or "")), '""', "", _quoted(text[:60]),
        ]))
    return ("\r\n".join(lines) + "\r\n").encode("cp1252", errors="replace")
