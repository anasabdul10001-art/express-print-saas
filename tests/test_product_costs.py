"""Per-product costs: purchase + supplier shipping + packaging feed profit."""
from app.database import SessionLocal
from app.models.order import OrderItem


def test_total_cost_drives_profit(client, register):
    headers, _ = register()
    body = {"sku": "C1", "title": "C1", "purchase_price": 1.0, "supplier_shipping_cost": 0.3,
            "packaging_cost": 0.2, "selling_price": 2.99}
    p = client.post("/products", headers=headers, json=body).json()
    assert float(p["unit_cost"]) == 1.5
    assert float(p["profit_per_unit"]) == 1.49


def test_cost_without_purchase_price_is_unknown(client, register):
    headers, _ = register()
    p = client.post("/products", headers=headers, json={"sku": "C2", "title": "C2", "packaging_cost": 0.2, "selling_price": 3}).json()
    assert p["unit_cost"] is None and p["profit_per_unit"] is None


def test_negative_cost_rejected(client, register):
    headers, _ = register()
    r = client.post("/products", headers=headers, json={"sku": "C3", "title": "C3", "packaging_cost": -1})
    assert r.status_code == 422


def test_order_snapshots_total_cost_and_old_orders_get_filled(client, register):
    headers, _ = register()
    pid = client.post("/products", headers=headers, json={"sku": "C4", "title": "C4", "selling_price": 3, "stock_quantity": 10}).json()["id"]
    assert client.post("/orders", headers=headers, json={"items": [{"product_id": pid, "quantity": 2}]}).status_code in (200, 201)
    assert client.get("/orders", headers=headers).json()[0]["total_profit"] is None  # cost unknown yet

    client.patch(f"/products/{pid}", headers=headers,
                 json={"purchase_price": 1, "supplier_shipping_cost": 0.5, "packaging_cost": 0.5})
    after = client.get("/orders", headers=headers).json()[0]
    assert float(after["total_profit"]) == 2.0  # (3 - 2) * 2

    # a later cost change must not rewrite the snapshot of that past order
    client.patch(f"/products/{pid}", headers=headers, json={"purchase_price": 2})
    assert float(client.get("/orders", headers=headers).json()[0]["total_profit"]) == 2.0
    client.post("/orders", headers=headers, json={"items": [{"product_id": pid, "quantity": 1}]})
    profits = sorted(float(o["total_profit"]) for o in client.get("/orders", headers=headers).json())
    assert profits == [0.0, 2.0]  # new order: 3 - (2+0.5+0.5); old order unchanged


def test_apply_cost_to_past_orders_corrects_wrong_snapshot(client, register):
    headers, _ = register()
    pid = client.post("/products", headers=headers, json={
        "sku": "C5", "title": "C5", "selling_price": 3, "stock_quantity": 10,
        "purchase_price": 1.20, "packaging_cost": 0.10}).json()["id"]
    client.post("/orders", headers=headers, json={"items": [{"product_id": pid, "quantity": 2}]})
    assert float(client.get("/orders", headers=headers).json()[0]["total_profit"]) == 3.4  # (3-1.3)*2

    # The true cost turns out lower; a plain edit alone must not rewrite history...
    client.patch(f"/products/{pid}", headers=headers,
                 json={"purchase_price": 0.78, "supplier_shipping_cost": 0.04, "packaging_cost": 0})
    assert float(client.get("/orders", headers=headers).json()[0]["total_profit"]) == 3.4

    # ...until the seller explicitly applies it to past orders.
    r = client.post(f"/products/{pid}/apply-cost-to-past-orders", headers=headers, json={})
    assert r.status_code == 200, r.text
    assert r.json()["order_items_updated"] == 1
    assert float(r.json()["unit_cost"]) == 0.82
    assert float(client.get("/orders", headers=headers).json()[0]["total_profit"]) == 4.36  # (3-0.82)*2


def test_apply_cost_to_past_orders_touches_only_own_product_and_tenant(client, register):
    headers, _ = register()
    other_headers, _ = register()
    pid = client.post("/products", headers=headers, json={
        "sku": "C6", "title": "C6", "selling_price": 3, "stock_quantity": 10,
        "purchase_price": 1}).json()["id"]
    other_pid = client.post("/products", headers=headers, json={
        "sku": "C7", "title": "C7", "selling_price": 3, "stock_quantity": 10,
        "purchase_price": 1}).json()["id"]
    client.post("/orders", headers=headers, json={"items": [{"product_id": pid, "quantity": 1}]})
    client.post("/orders", headers=headers, json={"items": [{"product_id": other_pid, "quantity": 1}]})

    # Another tenant cannot even see the product.
    assert client.post(f"/products/{pid}/apply-cost-to-past-orders",
                       headers=other_headers, json={}).status_code == 404

    client.patch(f"/products/{pid}", headers=headers, json={"purchase_price": 0.5})
    assert client.post(f"/products/{pid}/apply-cost-to-past-orders",
                       headers=headers, json={}).json()["order_items_updated"] == 1
    profits = sorted(float(o["total_profit"]) for o in client.get("/orders", headers=headers).json())
    assert profits == [2.0, 2.5]  # only C6 corrected; C7 keeps its snapshot


def test_apply_cost_to_past_orders_rejected_without_cost(client, register):
    headers, _ = register()
    pid = client.post("/products", headers=headers, json={
        "sku": "C8", "title": "C8", "selling_price": 3, "stock_quantity": 10}).json()["id"]
    r = client.post(f"/products/{pid}/apply-cost-to-past-orders", headers=headers, json={})
    assert r.status_code == 400
    assert "Einkaufspreis" in r.json()["detail"]


def test_apply_cost_to_past_orders_also_corrects_replacement_items(client, register):
    from app.models.order import Order
    from app.models.replacement import ReplacementShipment, ReplacementShipmentItem

    headers, _ = register()
    pid = client.post("/products", headers=headers, json={
        "sku": "C9", "title": "C9", "selling_price": 3, "stock_quantity": 10,
        "purchase_price": 1.30}).json()["id"]
    client.post("/orders", headers=headers, json={"items": [{"product_id": pid, "quantity": 1}]})

    db = SessionLocal()
    try:
        order = db.query(Order).first()
        shipment = ReplacementShipment(tenant_id=order.tenant_id, order_id=order.id,
                                       reason="ITEM_NOT_RECEIVED")
        db.add(shipment)
        db.flush()
        db.add(ReplacementShipmentItem(replacement_id=shipment.id, product_id=pid,
                                       product_title="C9", quantity=1, unit_cost=1.30))
        db.commit()
    finally:
        db.close()

    client.patch(f"/products/{pid}", headers=headers, json={"purchase_price": 0.82})
    r = client.post(f"/products/{pid}/apply-cost-to-past-orders", headers=headers, json={})
    assert r.status_code == 200, r.text
    assert r.json()["replacement_items_updated"] == 1
    db = SessionLocal()
    try:
        item = db.query(ReplacementShipmentItem).first()
        assert float(item.unit_cost) == 0.82
    finally:
        db.close()
