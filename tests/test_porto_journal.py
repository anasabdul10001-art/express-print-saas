"""Portokasse Buchungsjournal: import without duplicates, business and private report, exports."""
import io
import zipfile

from pypdf import PdfReader

from app.services import porto_journal_service as journal

# Same layout as a real export from portokasse.deutschepost.de (UTF-8 with BOM, CRLF).
JOURNAL = (
    "﻿Status;Datum;Betrag;Buchungsart;Marktplatz;Auftragsnr.;Belegtext\r\n"
    "verbucht;10.12.2026 18:29;-1,80;Kauf;nettodesk;1257800227;Portokauf\r\n"
    "verbucht;10.12.2026 18:25;-1,10;Kauf;nettodesk;1257799876;Portokauf\r\n"
    "verbucht;10.12.2026 17:48;30,00;Aufladung;Deutsche Post - Portokasse;1257794847;Paypal (dx63r1c5)\r\n"
    "verbucht;07.12.2026 18:20;-1,10;Kauf;Internetmarke;1257125238;Portokauf\r\n"
    "verbucht;07.12.2026 18:13;10,00;Aufladung;Deutsche Post - Portokasse;1257124055;Paypal (p3rffntk)\r\n"
    "verbucht;28.11.2026 09:00;-2,95;Kauf;nettodesk;1250000001;Portokauf\r\n"
).encode("utf-8")


def _upload(client, headers, content=JOURNAL, name="Buchungsjournal.csv"):
    return client.post("/portokasse/import", headers=headers, files={"file": (name, content, "text/csv")})


def test_parse_reads_german_numbers_dates_and_kinds():
    rows, errors = journal.parse(JOURNAL)
    assert errors == []
    assert len(rows) == 6
    top = rows[2]
    assert (str(top["amount"]), top["kind"], top["order_no"]) == ("30.00", "topup", "1257794847")
    assert top["booked_at"].strftime("%d.%m.%Y %H:%M") == "10.12.2026 17:48"
    assert rows[0]["kind"] == "purchase" and str(rows[0]["amount"]) == "-1.80"
    assert journal.parse_amount("1.234,56 €") == journal.parse_amount("1234.56")


def test_reupload_adds_nothing_twice(client, register):
    headers, _ = register()
    first = _upload(client, headers).json()
    assert (first["added"], first["duplicates"]) == (6, 0)
    again = _upload(client, headers).json()
    assert (again["added"], again["duplicates"]) == (0, 6)
    # An overlapping later export only adds its new rows.
    newer = JOURNAL + "verbucht;11.12.2026 08:00;-1,10;Kauf;nettodesk;1257900000;Portokauf\r\n".encode()
    assert _upload(client, headers, newer).json()["added"] == 1


def test_accounts_never_see_each_others_rows(client, register):
    a, _ = register()
    b, _ = register()
    _upload(client, a)
    assert _upload(client, b).json()["added"] == 6  # same order numbers, other account
    assert client.get("/portokasse/report", headers=b).json()["count"] == 6


def test_business_mode_keeps_top_ups_out_of_the_costs(client, register):
    headers, _ = register()
    _upload(client, headers)
    d = client.get("/portokasse/report", headers=headers, params={"mode": "gewerbe", "month": "2026-12"}).json()
    assert d["count"] == 5
    t = d["totals"]
    assert t["porto_expense"] == "4.00"  # 1.80 + 1.10 + 1.10 bought, top-ups not counted
    assert t["topped_up"] == "40.00" and t["money_transfer"] == "40.00"
    assert t["net"] == "36.00"
    assert d["stamps"] == 3 and d["via_nettodesk"] == 2
    top = next(r for r in d["rows"] if r["order_no"] == "1257794847")
    assert (top["payment_method"], top["reference"]) == ("Paypal", "dx63r1c5")
    assert top["kind_label"].startswith("Geldtransfer")
    assert [doc["document_no"] for doc in d["documents"]] == ["PK-001", "PK-002", "PK-003", "PK-004", "PK-005"]
    assert "dx63r1c5" in next(doc for doc in d["documents"] if doc["order_no"] == "1257794847")["evidence"]
    assert any("NettoDesk" in n for n in d["notes"])
    assert d["months"] == ["2026-12", "2026-11"]


def test_private_mode_is_a_plain_overview(client, register):
    headers, _ = register()
    _upload(client, headers)
    d = client.get("/portokasse/report", headers=headers, params={"mode": "privat"}).json()
    assert d["count"] == 6
    assert (d["totals"]["topped_up"], d["totals"]["stamps_bought"], d["totals"]["net"]) == ("40.00", "6.95", "33.05")
    assert "documents" not in d and "porto_expense" not in d["totals"]
    assert {r["kind_label"] for r in d["rows"]} == {"Aufladung", "Briefmarken-Kauf"}
    assert "receipt_text" not in d["rows"][0]


def test_date_range_filter(client, register):
    headers, _ = register()
    _upload(client, headers)
    d = client.get("/portokasse/report", headers=headers,
                   params={"mode": "privat", "start": "2026-12-07", "end": "2026-12-07"}).json()
    assert d["count"] == 2
    bad = client.get("/portokasse/report", headers=headers, params={"start": "2026-12-08", "end": "2026-12-01"})
    assert bad.status_code == 400
    assert client.get("/portokasse/report", headers=headers, params={"month": "2026-13"}).status_code == 400


def test_mode_is_saved_and_used_by_default(client, register):
    headers, _ = register()
    assert client.get("/portokasse/settings", headers=headers).json()["mode"] == "gewerbe"
    assert client.put("/portokasse/settings", headers=headers, json={"mode": "privat"}).json()["mode"] == "privat"
    assert client.put("/portokasse/settings", headers=headers, json={"mode": "x"}).status_code == 422
    _upload(client, headers)
    assert client.get("/portokasse/report", headers=headers).json()["mode"] == "privat"


def test_cancelled_rows_are_listed_but_not_counted(client, register):
    headers, _ = register()
    content = JOURNAL + "storniert;10.12.2026 19:00;-1,10;Kauf;nettodesk;1257800999;Portokauf\r\n".encode()
    _upload(client, headers, content)
    d = client.get("/portokasse/report", headers=headers, params={"mode": "gewerbe", "month": "2026-12"}).json()
    assert d["count"] == 6 and d["not_counted"] == 1
    assert d["totals"]["porto_expense"] == "4.00"
    assert len(d["documents"]) == 5


def test_wrong_file_and_broken_lines(client, register):
    headers, _ = register()
    r = _upload(client, headers, b"Datum;Betrag\n01.01.2026;1,00\n")
    assert r.status_code == 422 and "Buchungsart" in r.json()["detail"]
    broken = JOURNAL + "verbucht;gestern;-1,10;Kauf;nettodesk;1;Portokauf\r\n".encode()
    result = _upload(client, headers, broken).json()
    assert result["added"] == 6 and result["error_count"] == 1 and "Zeile 8" in result["errors"][0]


def test_cp1252_file_is_read_too(client, register):
    headers, _ = register()
    content = JOURNAL.decode("utf-8").lstrip("﻿").replace("Portokauf", "Portokauf Großbrief").encode("cp1252")
    assert _upload(client, headers, content).json()["added"] == 6


def test_exports_follow_the_mode(client, register):
    headers, _ = register()
    _upload(client, headers)
    params = {"mode": "gewerbe", "month": "2026-12"}
    csv_text = client.get("/portokasse/export.csv", headers=headers, params=params).content.decode("utf-8-sig")
    assert csv_text.splitlines()[0].startswith("Beleg-Nr.;Datum;Buchungsart;Einordnung;Betrag (EUR);Auftragsnr.")
    assert "-1,80" in csv_text and "dx63r1c5" in csv_text

    private = client.get("/portokasse/export.csv", headers=headers, params={"mode": "privat"})
    assert private.content.decode("utf-8-sig").splitlines()[0] == "Datum;Art;Nr.;Betrag (EUR);Status"
    assert 'filename="portokasse-uebersicht-alle.csv"' in private.headers["content-disposition"]

    xlsx = client.get("/portokasse/export.xlsx", headers=headers, params=params)
    assert xlsx.status_code == 200
    with zipfile.ZipFile(io.BytesIO(xlsx.content)) as z:
        assert "xl/worksheets/sheet3.xml" in z.namelist()  # Übersicht, Buchungen, Belegliste
        assert "Portokosten (Betriebsausgabe, EÜR)" in z.read("xl/worksheets/sheet1.xml").decode()
    with zipfile.ZipFile(io.BytesIO(client.get("/portokasse/export.xlsx", headers=headers,
                                               params={"mode": "privat"}).content)) as z:
        assert "xl/worksheets/sheet3.xml" not in z.namelist()

    pdf = client.get("/portokasse/export.pdf", headers=headers, params=params)
    assert pdf.headers["content-type"] == "application/pdf"
    text = "".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf.content)).pages)
    assert "Belegliste" in text and "Portokosten" in text
    private_pdf = client.get("/portokasse/export.pdf", headers=headers, params={"mode": "privat"})
    assert "Belegliste" not in "".join(p.extract_text() for p in PdfReader(io.BytesIO(private_pdf.content)).pages)


def test_delete_all_rows(client, register):
    headers, _ = register()
    _upload(client, headers)
    assert client.delete("/portokasse/entries", headers=headers).status_code == 204
    assert client.get("/portokasse/report", headers=headers).json()["count"] == 0


def test_needs_login(client):
    assert client.get("/portokasse/report").status_code == 401
