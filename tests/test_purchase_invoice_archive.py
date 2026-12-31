"""Purchase-invoice archive: scan-crop photos to PDF, filters, ZIP export
with the already-issued sales invoices, encryption at rest, tenant isolation."""
import base64
import io
import zipfile
from datetime import date
from decimal import Decimal

from PIL import Image, ImageDraw, ImageFont

from app.database import SessionLocal
from app.models.expense import ExpenseReceipt
from app.models.sales_invoice import SalesInvoice
from app.models.tenant import Tenant
from app.services.invoice_ai_service import parse_receipt


def _receipt_photo() -> bytes:
    """A white receipt photographed rotated on a dark table."""
    receipt = Image.new("RGB", (560, 950), (250, 250, 248))
    draw = ImageDraw.Draw(receipt)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 34)
    except OSError:
        font = ImageFont.load_default()
    for i, line in enumerate(["LIDL", "Klebeband 2,49", "SUMME EUR 7,48", "31.12.2026"]):
        draw.text((45, 45 + i * 90), line, fill=(20, 20, 20), font=font)
    rotated = receipt.rotate(16, expand=True, fillcolor=(70, 52, 40))
    photo = Image.new("RGB", (1150, 1450), (70, 52, 40))
    photo.paste(rotated, (170, 130))
    buffer = io.BytesIO()
    photo.save(buffer, format="JPEG", quality=92)
    return buffer.getvalue()


def _expense(client, headers, **extra):
    body = {"description": "Klebeband", "amount": 7.48, "expense_date": "2026-12-31",
            "category": "Verpackung", "supplier": "Lidl", "vat_amount": 1.19, **extra}
    r = client.post("/expenses", headers=headers, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def test_scan_crops_photo_to_pdf_and_preview(client, register):
    headers, _ = register()
    r = client.post("/expenses/scan", headers=headers,
                    files={"file": ("foto.jpg", _receipt_photo(), "image/jpeg")})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["detected"] is True
    assert base64.b64decode(data["pdf_base64"]).startswith(b"%PDF")
    assert data["preview_base64"]
    # Nothing was booked by scanning alone.
    assert client.get("/expenses", headers=headers).json() == []


def test_photo_receipt_is_stored_as_encrypted_pdf_not_raw_photo(client, register):
    headers, _ = register()
    expense = _expense(client, headers)
    assert expense["vat_amount"] == "1.19"
    r = client.post(f"/expenses/{expense['id']}/receipts", headers=headers,
                    files={"file": ("lidl-foto.jpg", _receipt_photo(), "image/jpeg")})
    assert r.status_code == 201, r.text
    assert r.json()["file_name"] == "lidl-foto.pdf"
    with SessionLocal() as db:
        stored = db.query(ExpenseReceipt).one()
        assert stored.content_type == "application/pdf"
        assert stored.file_data.startswith(b"NDENC1:")  # encrypted at rest
        assert b"%PDF" not in stored.file_data[:64]
    got = client.get(f"/expenses/{expense['id']}/receipts/{r.json()['id']}", headers=headers)
    assert got.content.startswith(b"%PDF")


def test_keep_original_stores_photo_next_to_scanned_pdf(client, register):
    headers, _ = register()
    expense = _expense(client, headers)
    r = client.post(f"/expenses/{expense['id']}/receipts", headers=headers,
                    files={"file": ("lidl.jpg", _receipt_photo(), "image/jpeg")},
                    data={"keep_original": "true"})
    assert r.status_code == 201, r.text
    rows = client.get("/expenses", headers=headers).json()
    assert sorted(x["file_name"] for x in rows[0]["receipts"]) == ["lidl.pdf", "original-lidl.jpg"]


def test_filters_by_month_category_and_search(client, register):
    headers, _ = register()
    _expense(client, headers)
    _expense(client, headers, description="Claude Abo", supplier="Anthropic",
             category="Abos/Software", expense_date="2026-11-15", amount=20)
    assert len(client.get("/expenses", headers=headers, params={"month": "2026-12"}).json()) == 1
    assert len(client.get("/expenses", headers=headers,
                          params={"category": "Abos/Software"}).json()) == 1
    assert len(client.get("/expenses", headers=headers, params={"q": "lidl"}).json()) == 1
    assert len(client.get("/expenses", headers=headers).json()) == 2


def _sales_invoice(number="RE-2026-0001"):
    with SessionLocal() as db:
        tenant = db.query(Tenant).first()
        db.add(SalesInvoice(tenant_id=tenant.id, number=number, kind="invoice",
                            issue_date=date(2026, 12, 20), gross_amount=Decimal("4.19"),
                            data="{}", pdf=b"%PDF-1.4 sales invoice"))
        db.commit()


def test_archive_export_separates_purchase_and_sales_with_csv(client, register):
    headers, _ = register()
    expense = _expense(client, headers)
    client.post(f"/expenses/{expense['id']}/receipts", headers=headers,
                files={"file": ("lidl.jpg", _receipt_photo(), "image/jpeg")})
    _sales_invoice()

    r = client.get("/expenses/archive/export.zip", headers=headers, params={"kind": "all"})
    assert r.status_code == 200, r.text
    with zipfile.ZipFile(io.BytesIO(r.content)) as archive:
        names = archive.namelist()
        csv_text = archive.read("rechnungen.csv").decode("utf-8-sig")
    assert any(n.startswith("Einkaufsrechnungen/2026-12/Verpackung/") and n.endswith(".pdf")
               for n in names), names
    assert "Verkaufsrechnungen/2026-12/RE-2026-0001.pdf" in names
    assert "Einkauf" in csv_text and "Lidl" in csv_text and "7,48" in csv_text
    assert "Verkauf" in csv_text and "RE-2026-0001" in csv_text

    r = client.get("/expenses/archive/export.zip", headers=headers, params={"kind": "sales"})
    with zipfile.ZipFile(io.BytesIO(r.content)) as archive:
        assert not any(n.startswith("Einkaufsrechnungen/") for n in archive.namelist())
    # Exporting never issues or re-numbers a sales invoice.
    sales = client.get("/sales-invoices", headers=headers, params={"month": "2026-12"}).json()
    assert [s["number"] for s in sales] == ["RE-2026-0001"]


def test_archive_is_isolated_per_tenant(client, register):
    owner, _ = register()
    expense = _expense(client, owner)
    client.post(f"/expenses/{expense['id']}/receipts", headers=owner,
                files={"file": ("lidl.jpg", _receipt_photo(), "image/jpeg")})
    other, _ = register()
    assert client.get("/expenses", headers=other).json() == []
    r = client.get("/expenses/archive/export.zip", headers=other, params={"kind": "all"})
    with zipfile.ZipFile(io.BytesIO(r.content)) as archive:
        assert archive.namelist() == ["rechnungen.csv", "LIESMICH.txt"]


def test_parse_receipt_fields_and_category():
    fields = parse_receipt('{"supplier":"Lidl","description":"Klebeband und Papier",'
                           '"invoice_number":"","invoice_date":"2026-12-31","total":7.48,'
                           '"vat_amount":1.19,"category":"Verpackung"}')
    assert fields["supplier"] == "Lidl" and fields["total"] == Decimal("7.48")
    assert fields["vat_amount"] == Decimal("1.19") and fields["category"] == "Verpackung"
    assert parse_receipt('{"category":"Unsinn"}')["category"] == "Sonstiges"


def test_duplicate_purchase_invoice_blocked_and_confirmable(client, register):
    headers, _ = register()
    first = _expense(client, headers, invoice_number="LDL-123")
    pdf = b"%PDF-1.4 lidl invoice"
    r = client.post(f"/expenses/{first['id']}/receipts", headers=headers,
                    files={"file": ("lidl.pdf", pdf, "application/pdf")})
    assert r.status_code == 201, r.text

    # Same seller + invoice number.
    r = client.post("/expenses", headers=headers, json={
        "description": "Nochmal", "amount": 9.99, "expense_date": "2026-12-30",
        "supplier": "lidl", "invoice_number": "ldl 123"})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "duplicate_invoice"
    assert detail["existing"]["expense_date"] == "2026-12-31"
    assert detail["existing"]["amount"] == "7.48"

    # Same seller + date + total, no invoice number.
    r = client.post("/expenses", headers=headers, json={
        "description": "Nochmal", "amount": 7.48, "expense_date": "2026-12-31",
        "supplier": "Lidl"})
    assert r.status_code == 409, r.text

    # Pre-check names the existing record; identical file matches by hash.
    r = client.post("/expenses/check-duplicate", headers=headers,
                    data={"supplier": "Anderer", "expense_date": "2026-01-01", "amount": "1"},
                    files={"file": ("kopie.pdf", pdf, "application/pdf")})
    assert r.json()["duplicate"] is True
    assert r.json()["reason"] == "gleiche Datei"

    # Identical receipt file cannot be attached again without confirmation.
    other = _expense(client, headers, description="Papier", supplier="Kaufland",
                     amount=3.0, expense_date="2026-12-29")
    r = client.post(f"/expenses/{other['id']}/receipts", headers=headers,
                    files={"file": ("kopie.pdf", pdf, "application/pdf")})
    assert r.status_code == 409, r.text
    r = client.post(f"/expenses/{other['id']}/receipts", headers=headers,
                    files={"file": ("kopie.pdf", pdf, "application/pdf")},
                    data={"allow_duplicate": "true"})
    assert r.status_code == 201, r.text

    # Explicit confirmation saves a field duplicate.
    r = client.post("/expenses", headers=headers, json={
        "description": "Bewusst doppelt", "amount": 7.48,
        "expense_date": "2026-12-31", "supplier": "Lidl",
        "allow_duplicate": True})
    assert r.status_code == 201, r.text
