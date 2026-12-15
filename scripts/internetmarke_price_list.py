"""
Turns a Deutsche Post INTERNETMARKE partner price list (CSV from developer.dhl.com, "Produkt-/Preisliste
für Partner") into the JSON table that app/services/internetmarke_products.py loads.

    python scripts/internetmarke_price_list.py 20261116_PARTNER_PPL61.csv \
        app/services/internetmarke_ppl610.json --from 2027-01-01

--from is the day the list takes over from the one before it (no product of it is offered earlier, even
if its own start date in the file is older). --to is the last day of the list; leave it out for the newest
list, which then stays valid until a newer list is entered. Kompaktbrief and Großbrief are put first (the
first domestic product is preselected when buying), the rest keep the order of the file.
"""

import argparse
import csv
import io
import json
from datetime import date, datetime
from pathlib import Path

FIRST = ("Kompaktbrief", "Großbrief")
NO_END = date.max


def _int(value: str) -> int | None:
    value = value.strip()
    return int(value) if value else None


def _cents(value: str) -> int:
    euros, _, cents = value.strip().partition(",")
    return int(euros) * 100 + int((cents + "00")[:2])


def _day(value: str) -> date:
    return datetime.strptime(value.strip(), "%d.%m.%Y").date()


def read(path: Path) -> list[dict]:
    raw = path.read_bytes()
    # The files are Windows-1252; list 6.10 carries one stray 0x81 byte (in a remark column), which is no
    # character in that code page.
    text = raw.replace(b"\x81", b"").decode("cp1252")
    return list(csv.DictReader(io.StringIO(text, newline=""), delimiter=";"))


def convert(rows: list[dict], list_from: date | None, list_to: date) -> list[dict]:
    products = []
    for r in rows:
        valid_from = _day(r["PROD_GUEAB"])
        if list_from and valid_from < list_from:
            valid_from = list_from
        products.append({
            "code": int(r["PROD_ID"]),
            "name": r["PROD_NAME"].strip(),
            "price_cents": _cents(r["PROD_BRPREIS"]),
            "valid_from": valid_from.isoformat(),
            "valid_to": list_to.isoformat(),
            "international": r["PROD_AUSR"].strip() == "I",
            "tracking": r["T&T"].strip() == "1",
            "contract_required": r["INTMA_VERTRAG"].strip().lower() == "ja",
            "min_length_mm": _int(r["MINL"]),
            "max_length_mm": _int(r["MAXL"]),
            "min_width_mm": _int(r["MINB"]),
            "max_width_mm": _int(r["MAXB"]),
            "max_height_mm": _int(r["MAXH"]),
            "min_weight_g": _int(r["MING"]),
            "max_weight_g": _int(r["MAXG"]),
            "note": r["PROD_ANM"].strip(),
        })
    first = [p for name in FIRST for p in products if p["name"] == name]
    return first + [p for p in products if p not in first]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("csv", type=Path)
    parser.add_argument("json", type=Path)
    parser.add_argument("--from", dest="list_from", type=date.fromisoformat)
    parser.add_argument("--to", dest="list_to", type=date.fromisoformat, default=NO_END)
    args = parser.parse_args()
    products = convert(read(args.csv), args.list_from, args.list_to)
    lines = ",\n".join("  " + json.dumps(p, ensure_ascii=False) for p in products)
    args.json.write_text(f"[\n{lines}\n]\n", encoding="utf-8")
    print(f"{len(products)} products written to {args.json}")


if __name__ == "__main__":
    main()
