"""The "Verpackt" mark the pick list is built from."""


def _order(client, headers, sku):
    product = client.post("/products", headers=headers, json={
        "sku": sku, "title": f"Produkt {sku}", "selling_price": 5, "stock_quantity": 9, "shelf_location": "6"}).json()
    return client.post("/orders", headers=headers, json={
        "external_order_ref": f"R-{sku}", "items": [{"product_id": product["id"], "quantity": 2}]}).json()["id"]


def _packed(client, headers):
    return {o["id"]: o["packed_at"] for o in client.get("/orders", headers=headers).json()}


def test_new_orders_are_not_packed_and_can_be_marked_and_unmarked(client, register):
    headers, _ = register()
    first, second = _order(client, headers, "P1"), _order(client, headers, "P2")
    assert _packed(client, headers) == {first: None, second: None}

    r = client.patch("/orders/packed", headers=headers, json={"order_ids": [first, second]})
    assert r.status_code == 200 and r.json()["updated"] == 2
    stamps = _packed(client, headers)
    assert stamps[first] and stamps[second]

    # Packing again keeps the first time; unpacking puts it back on the pick list.
    client.patch("/orders/packed", headers=headers, json={"order_ids": [first]})
    assert _packed(client, headers)[first] == stamps[first]
    client.patch("/orders/packed", headers=headers, json={"order_ids": [first], "packed": False})
    assert _packed(client, headers) == {first: None, second: stamps[second]}


def test_other_sellers_orders_cannot_be_marked(client, register):
    owner, _ = register()
    other, _ = register()
    order_id = _order(client, owner, "P3")
    r = client.patch("/orders/packed", headers=other, json={"order_ids": [order_id]})
    assert r.status_code == 404
    assert _packed(client, owner)[order_id] is None


def test_an_empty_list_is_refused(client, register):
    headers, _ = register()
    assert client.patch("/orders/packed", headers=headers, json={"order_ids": []}).status_code == 422
