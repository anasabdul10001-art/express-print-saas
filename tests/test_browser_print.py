"""Browser printing: existing labels printed from the browser dialog.

Reads only - no postage bought, no order changed - and strictly tenant-scoped.
"""

import io

from fpdf import FPDF
from pypdf import PdfReader


def _label_pdf(text="Etikett"):
    pdf = FPDF(unit="mm", format=(100, 150))
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 20)
    pdf.cell(0, 20, text)
    return bytes(pdf.output())


def _order_with_label(client, headers, sku):
    product = client.post("/products", headers=headers, json={
        "sku": sku, "title": "Browser Print Product", "selling_price": 20,
        "purchase_price": 10, "stock_quantity": 10}).json()
    client.post("/print-agents", headers=headers, json={"name": "Agent"})
    order = client.post("/orders", headers=headers,
                        json={"items": [{"product_id": product["id"], "quantity": 1}]}).json()
    ok = client.post(f"/print-jobs/order/{order['id']}/upload-label", headers=headers,
                     files={"file": ("label.pdf", _label_pdf(), "application/pdf")})
    assert ok.status_code == 201, ok.text
    return order


def _order_without_label(client, headers, sku):
    product = client.post("/products", headers=headers, json={
        "sku": sku, "title": "No Label Product", "selling_price": 20,
        "purchase_price": 10, "stock_quantity": 10}).json()
    return client.post("/orders", headers=headers,
                       json={"items": [{"product_id": product["id"], "quantity": 1}]}).json()


def _page_mm(pdf_bytes):
    page = PdfReader(io.BytesIO(pdf_bytes)).pages[0]
    return float(page.mediabox.width) * 25.4 / 72, float(page.mediabox.height) * 25.4 / 72


def test_browser_print_single_label_original_and_fitted(client, register):
    headers, _ = register()
    order = _order_with_label(client, headers, "BP-1")
    status_before = client.get("/orders", headers=headers).json()[0]["status"]

    original = client.get(f"/print-jobs/browser/order/{order['id']}", headers=headers)
    assert original.status_code == 200
    assert original.headers["content-type"] == "application/pdf"
    assert "inline" in original.headers["content-disposition"]
    width, height = _page_mm(original.content)
    assert abs(width - 100) < 1 and abs(height - 150) < 1

    for paper, expected in (("100x150", (100, 150)), ("100x200", (100, 200)),
                            ("a6", (105, 148)), ("a4", (210, 297))):
        fitted = client.get(f"/print-jobs/browser/order/{order['id']}?paper={paper}", headers=headers)
        assert fitted.status_code == 200
        width, height = _page_mm(fitted.content)
        assert abs(width - expected[0]) < 1 and abs(height - expected[1]) < 1

    assert client.get(f"/print-jobs/browser/order/{order['id']}?paper=letter",
                      headers=headers).status_code == 422
    # Reading the label changed nothing about the order.
    assert client.get("/orders", headers=headers).json()[0]["status"] == status_before
    assert client.get("/orders", headers=headers).json()[0]["has_browser_label"] is True


def test_browser_print_fitted_label_content_is_visible(client, register):
    """The fitted 100x150 page must actually carry the label, not a blank
    page: exact portrait mediabox and the label text inside it."""
    headers, _ = register()
    order = _order_with_label(client, headers, "BP-6")
    fitted = client.get(f"/print-jobs/browser/order/{order['id']}?paper=100x150",
                        headers=headers)
    assert fitted.status_code == 200
    page = PdfReader(io.BytesIO(fitted.content)).pages[0]
    width, height = _page_mm(fitted.content)
    assert abs(width - 100) < 0.5 and abs(height - 150) < 0.5
    assert "Etikett" in (page.extract_text() or "")


def test_browser_print_png_payload_shows_label(client, register):
    """format=png: exact page size + a high-res picture that actually
    contains the label ink, for the auto-opening print dialog."""
    import base64

    from PIL import Image
    headers, _ = register()
    order = _order_with_label(client, headers, "BP-7")
    response = client.get(
        f"/print-jobs/browser/order/{order['id']}?paper=100x150&format=png",
        headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert abs(data["width_mm"] - 100) < 0.5
    assert abs(data["height_mm"] - 150) < 0.5
    assert len(data["images"]) == 1
    image = Image.open(io.BytesIO(base64.b64decode(data["images"][0])))
    # 12 px/mm on 100x150 mm, and not a blank white page.
    assert abs(image.width - 1200) <= 2 and abs(image.height - 1800) <= 2
    assert image.convert("L").getextrema()[0] < 128

    batch = client.post("/print-jobs/browser/batch", headers=headers, json={
        "order_ids": [order["id"], order["id"]],
        "paper": "100x150", "format": "png"})
    assert batch.status_code == 200
    assert len(batch.json()["images"]) == 2
    assert batch.headers["x-labels-printed"] == "2"


def test_browser_print_dialog_opens_with_loaded_image():
    """Regression: printing the PDF tab raced Chrome's PDF viewer and the
    preview was blank; Ctrl+P and any visible tab/PDF page were rejected
    by the owner. The click must go straight to the print dialog: label
    image on an exact-size @page inside an off-screen rendered iframe,
    printed only after the image decoded, no new tab."""
    from pathlib import Path
    orders = (Path(__file__).parent.parent / "frontend/app/orders.html").read_text(encoding="utf-8")
    section = orders[orders.index("function browserPrintHtml"):
                     orders.index("function browserPrintSelected")]
    assert "format=png" in section
    assert "@page { size:" in section
    assert "img.decode()" in section
    assert "win.print()" in section
    assert "left:-10000px" in section
    code = "\n".join(line for line in section.splitlines() if not line.strip().startswith("//"))
    assert "display:none" not in code  # a comment there explains why
    assert "window.open" not in section
    assert "Strg+P" not in orders


def test_browser_print_without_label_is_refused(client, register):
    headers, _ = register()
    order = _order_without_label(client, headers, "BP-2")
    response = client.get(f"/print-jobs/browser/order/{order['id']}", headers=headers)
    assert response.status_code == 400
    assert "kein Etikett" in response.json()["detail"]
    assert client.get("/orders", headers=headers).json()[0]["has_browser_label"] is False


def test_browser_print_batch_skips_orders_without_label(client, register):
    headers, _ = register()
    with_label = _order_with_label(client, headers, "BP-3")
    without = _order_without_label(client, headers, "BP-4")

    response = client.post("/print-jobs/browser/batch", headers=headers, json={
        "order_ids": [with_label["id"], without["id"]], "paper": "100x150"})
    assert response.status_code == 200
    assert response.headers["x-labels-printed"] == "1"
    assert response.headers["x-labels-skipped"] == "1"
    assert len(PdfReader(io.BytesIO(response.content)).pages) == 1

    none = client.post("/print-jobs/browser/batch", headers=headers,
                       json={"order_ids": [without["id"]]})
    assert none.status_code == 400


def test_browser_print_is_tenant_scoped_and_authenticated(client, register):
    headers, _ = register()
    order = _order_with_label(client, headers, "BP-5")
    other_headers, _ = register()

    assert client.get(f"/print-jobs/browser/order/{order['id']}",
                      headers=other_headers).status_code == 404
    batch = client.post("/print-jobs/browser/batch", headers=other_headers,
                        json={"order_ids": [order["id"]]})
    assert batch.status_code == 400  # skipped as not theirs, nothing leaked
    assert client.get(f"/print-jobs/browser/order/{order['id']}").status_code == 401
    assert client.post("/print-jobs/browser/batch",
                       json={"order_ids": [order["id"]]}).status_code == 401
