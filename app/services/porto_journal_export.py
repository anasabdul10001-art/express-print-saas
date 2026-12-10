"""
Portokasse report as CSV, Excel (.xlsx) or PDF, in the mode the report was made in.

The .xlsx is written by hand (a few XML files in a ZIP) so no extra library is needed.
"""

import csv
import io
import zipfile
from decimal import Decimal
from xml.sax.saxutils import escape

from fpdf import FPDF

from app.services.export_service import safe_cell

TITLES = {"gewerbe": "Portokasse - Portokosten (Gewerbe / Kleinunternehmer)",
          "privat": "Portokasse - Persönliche Übersicht"}


def _de(value: str) -> str:
    return f"{Decimal(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _period(report: dict) -> str:
    if not report["start"] and not report["end"]:
        return "Gesamter Zeitraum"
    fmt = lambda iso: ".".join(reversed(iso.split("-"))) if iso else "…"
    return f"{fmt(report['start'])} bis {fmt(report['end'])}"


def summary(report: dict) -> list[tuple[str, str]]:
    t = report["totals"]
    if report["mode"] == "gewerbe":
        lines = [("Portokosten (Betriebsausgabe, EÜR)", t["porto_expense"]),
                 (f"davon Briefmarken gekauft ({report['stamps']})", t["stamps_bought"]),
                 ("davon Erstattungen", t["refunded"]),
                 ("Aufladungen (Geldtransfer, kein Aufwand)", t["topped_up"])]
        if Decimal(t["paid_out"]):
            lines.append(("Auszahlungen (kein Aufwand)", t["paid_out"]))
    else:
        lines = [("Aufgeladen", t["topped_up"]),
                 (f"Briefmarken gekauft ({report['stamps']})", t["stamps_bought"])]
        if Decimal(t["refunded"]):
            lines.append(("Erstattet", t["refunded"]))
        if Decimal(t["paid_out"]):
            lines.append(("Ausgezahlt", t["paid_out"]))
    lines.append(("Saldo der Bewegungen im Zeitraum", t["net"]))
    return lines


def columns(mode: str) -> list[tuple[str, str]]:
    if mode == "gewerbe":
        return [("document_no", "Beleg-Nr."), ("date", "Datum"), ("booking_type", "Buchungsart"),
                ("kind_label", "Einordnung"), ("amount", "Betrag (EUR)"), ("order_no", "Auftragsnr."),
                ("receipt_text", "Belegtext"), ("reference", "Zahlungsreferenz"), ("marketplace", "Marktplatz"),
                ("status", "Status")]
    return [("date", "Datum"), ("kind_label", "Art"), ("order_no", "Nr."), ("amount", "Betrag (EUR)"),
            ("status", "Status")]


def _cell(row: dict, key: str) -> str:
    value = row.get(key, "")
    if key == "status" and not row["counted"]:
        return f"{value} (nicht gezählt)"
    return value


def to_csv(report: dict) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    cols = columns(report["mode"])
    writer.writerow([label for _, label in cols])
    for row in report["rows"]:
        writer.writerow([_de(row["amount"]) if key == "amount" else safe_cell(_cell(row, key)) for key, _ in cols])
    return ("﻿" + out.getvalue()).encode("utf-8")  # BOM so Excel reads the umlauts


# ---------- xlsx ----------

def _col(n: int) -> str:
    name = ""
    while n:
        n, rest = divmod(n - 1, 26)
        name = chr(65 + rest) + name
    return name


def _sheet(rows: list[list], widths: list[int] | None = None) -> str:
    body = []
    for r, values in enumerate(rows, start=1):
        cells = []
        for c, value in enumerate(values, start=1):
            ref = f"{_col(c)}{r}"
            if isinstance(value, Decimal):
                cells.append(f'<c r="{ref}" s="1"><v>{value}</v></c>')
            elif value not in (None, ""):
                bold = ' s="2"' if r == 1 else ""
                cells.append(f'<c r="{ref}" t="inlineStr"{bold}><is><t xml:space="preserve">'
                             f'{escape(str(value))}</t></is></c>')
        body.append(f'<row r="{r}">{"".join(cells)}</row>')
    cols = "".join(f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
                   for i, w in enumerate(widths or [], start=1))
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            + (f"<cols>{cols}</cols>" if cols else "") + f'<sheetData>{"".join(body)}</sheetData></worksheet>')


def to_xlsx(report: dict) -> bytes:
    cols = columns(report["mode"])
    overview = [[TITLES[report["mode"]]], ["Zeitraum", _period(report)], [],
                *[[label, Decimal(value)] for label, value in summary(report)]]
    for note in report.get("notes", []):
        overview.append([note])
    sheets = [("Übersicht", _sheet(overview, widths=[48, 18])),
              ("Buchungen", _sheet([[label for _, label in cols]] + [
                  [Decimal(row["amount"]) if key == "amount" else _cell(row, key) for key, _ in cols]
                  for row in report["rows"]], widths=[18 if k != "receipt_text" else 26 for k, _ in cols]))]
    if report["mode"] == "gewerbe":
        sheets.append(("Belegliste", _sheet(
            [["Beleg-Nr.", "Datum", "Auftragsnr.", "Einordnung", "Betrag (EUR)", "Aufzubewahren"]]
            + [[d["document_no"], d["date"], d["order_no"], d["kind_label"], Decimal(d["amount"]), d["evidence"]]
               for d in report["documents"]], widths=[11, 17, 14, 30, 13, 50])))

    content_types = "".join(
        f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(1, len(sheets) + 1))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" '
                   'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                   '<Override PartName="/xl/styles.xml" '
                   'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                   f"{content_types}</Types>")
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                   'relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/workbook.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   + "".join(f'<sheet name="{escape(name)}" sheetId="{i}" r:id="rId{i}"/>'
                             for i, (name, _) in enumerate(sheets, start=1))
                   + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   + "".join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/'
                             f'2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
                             for i in range(1, len(sheets) + 1))
                   + f'<Relationship Id="rId{len(sheets) + 1}" Type="http://schemas.openxmlformats.org/'
                     'officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
        z.writestr("xl/styles.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                   '<numFmts count="1"><numFmt numFmtId="164" formatCode="#,##0.00 &quot;€&quot;"/></numFmts>'
                   '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
                   '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
                   '<fills count="2"><fill><patternFill patternType="none"/></fill>'
                   '<fill><patternFill patternType="gray125"/></fill></fills>'
                   '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
                   '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
                   '<cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
                   '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
                   '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
                   '</styleSheet>')
        for i, (_, xml) in enumerate(sheets, start=1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", xml)
    return buffer.getvalue()


# ---------- pdf ----------

def _text(value) -> str:
    """The built-in PDF font only knows Windows-1252."""
    return str(value).encode("cp1252", "replace").decode("cp1252")


def _table(pdf: FPDF, header: list[str], rows: list[list[str]], widths: list[float], right: set[int]) -> None:
    def head():
        pdf.set_font("Helvetica", "B", 8)
        pdf.set_fill_color(241, 245, 249)
        for i, label in enumerate(header):
            pdf.cell(widths[i], 6, _text(label), border=1, fill=True, align="R" if i in right else "L")
        pdf.ln()
        pdf.set_font("Helvetica", size=8)

    head()
    for values in rows:
        if pdf.get_y() > pdf.h - 18:
            pdf.add_page()
            head()
        for i, value in enumerate(values):
            text = _text(value)
            while text and pdf.get_string_width(text) > widths[i] - 2:
                text = text[:-2] + "…" if len(text) > 2 else ""
                text = _text(text)
            pdf.cell(widths[i], 5.5, text, border=1, align="R" if i in right else "L")
        pdf.ln()


def to_pdf(report: dict) -> bytes:
    business = report["mode"] == "gewerbe"
    pdf = FPDF(orientation="L" if business else "P", format="A4", unit="mm")
    pdf.core_fonts_encoding = "windows-1252"
    pdf.set_margins(12, 12, 12)
    pdf.set_auto_page_break(auto=True, margin=12)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(0, 8, _text(TITLES[report["mode"]]), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", size=10)
    pdf.cell(0, 6, _text(f"Zeitraum: {_period(report)}   ·   {report['count']} Buchungen"),
             new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    for label, value in summary(report):
        last = label.startswith("Saldo") or label.startswith("Portokosten")
        pdf.set_font("Helvetica", "B" if last else "", 10)
        pdf.cell(110, 6, _text(label))
        pdf.cell(35, 6, _text(f"{_de(value)} €"), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    cols = columns(report["mode"])
    if business:
        cols = [c for c in cols if c[0] not in ("marketplace",)]
        widths = [18, 28, 24, 52, 22, 25, 42, 30, 32]
    else:
        widths = [34, 46, 36, 30, 40]
    money = {i for i, (key, _) in enumerate(cols) if key == "amount"}
    _table(pdf, [label for _, label in cols],
           [[_de(r["amount"]) if key == "amount" else _cell(r, key) for key, _ in cols] for r in report["rows"]],
           widths, money)

    if business:
        pdf.ln(5)
        pdf.set_font("Helvetica", "B", 11)
        pdf.cell(0, 7, "Belegliste", new_x="LMARGIN", new_y="NEXT")
        _table(pdf, ["Beleg-Nr.", "Datum", "Auftragsnr.", "Einordnung", "Betrag (EUR)", "Aufzubewahren"],
               [[d["document_no"], d["date"], d["order_no"], d["kind_label"], _de(d["amount"]), d["evidence"]]
                for d in report["documents"]], [20, 30, 28, 58, 26, 111], {4})
        pdf.ln(4)
        pdf.set_font("Helvetica", size=8)
        for note in report.get("notes", []):
            pdf.multi_cell(0, 4.5, _text("• " + note), new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())
