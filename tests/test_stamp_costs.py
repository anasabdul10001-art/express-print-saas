"""Deutsche Post stamps bought through NettoDesk are a shipping cost: in the order's profit, the
accounting overview, the EÜR (on the day they were paid) - and never twice."""
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from app.database import SessionLocal
from app.models.internetmarke import InternetmarkePurchase
from app.models.order import Order

YEARS = {"start": "2026-01-01", "end": "2027-12-31"}
SOLD = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


def _tenant(client, headers):
    return uuid.UUID(client.get("/auth/me", headers=headers).json()["tenant_id"])


def _order(tenant_id, ref="1-1", total="10.00", when=SOLD, **extra):
    with SessionLocal() as db:
        order = Order(tenant_id=tenant_id, external_order_ref=ref, status=extra.pop("status", "shipped"),
                      ebay_buyer_total=Decimal(total), ordered_at=when, **extra)
        db.add(order)
        db.commit()
        return order.id


def _stamp(tenant_id, order_id, cents=180, status="BOUGHT", when=SOLD, **extra):
    with SessionLocal() as db:
        db.add(InternetmarkePurchase(tenant_id=tenant_id, order_id=order_id, shop_order_id=str(uuid.uuid4())[:20],
                                     product_code=21, price_cents=cents, status=status, created_at=when,
                                     terms_accepted_at=when, **extra))
        db.commit()


def _summary(client, headers, start="2026-12-01", end="2026-12-31"):
    r = client.get("/accounting/summary", headers=headers, params={"start": start, "end": end, "group_by": "none"})
    assert r.status_code == 200, r.text
    return r.json()["totals"]


def _euer(client, headers):
    r = client.get("/accounting/euer", headers=headers, params={**YEARS, "group_by": "year"})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_bought_stamp_lowers_the_profit_of_its_order(client, register):
    headers, _ = register()
    tid = _tenant(client, headers)
    oid = _order(tid)
    _stamp(tid, oid, 180)
    totals = _summary(client, headers)
    assert Decimal(totals["shipping_labels"]) == Decimal("1.80")
    assert Decimal(totals["net_profit"]) == Decimal("8.20")
    order = next(o for o in client.get("/orders", headers=headers).json() if o["id"] == str(oid))
    assert Decimal(order["stamp_cost"]) == Decimal("1.80")
    assert Decimal(order["total_profit"]) == Decimal("8.20")


def test_ebay_label_and_stamp_both_count_and_failed_stamps_not(client, register):
    headers, _ = register()
    tid = _tenant(client, headers)
    oid = _order(tid, shipping_label_cost=Decimal("1.20"))
    _stamp(tid, oid, 110, status="FAILED")
    _stamp(tid, oid, 180)
    assert Decimal(_summary(client, headers)["shipping_labels"]) == Decimal("3.00")
    other = _order(tid, ref="2-2")
    _stamp(tid, other, 110, status="FAILED")
    order = next(o for o in client.get("/orders", headers=headers).json() if o["id"] == str(other))
    assert order["stamp_cost"] is None and Decimal(order["total_profit"]) == Decimal("10.00")


def test_a_kept_stamp_counts_once_on_the_day_it_was_bought(client, register):
    headers, _ = register()
    tid = _tenant(client, headers)
    refunded = _order(tid, ref="1-1", status="canceled")
    _stamp(tid, None, 180, when=datetime(2026, 12, 5, 9, tzinfo=timezone.utc),
           previous_order_id=refunded, spare_since=SOLD)
    totals = _summary(client, headers)
    assert Decimal(totals["shipping_labels"]) == Decimal("1.80")
    assert Decimal(_euer(client, headers)["total"]["labels"]) == Decimal("1.80")


def test_euer_counts_the_stamp_when_it_was_paid_and_not_twice(client, register):
    headers, _ = register()
    tid = _tenant(client, headers)
    oid = _order(tid)  # sold 2026
    _stamp(tid, oid, 180, when=datetime(2027, 1, 2, 10, tzinfo=timezone.utc))  # paid 2027
    report = _euer(client, headers)
    y2026, y2027 = report["periods"]
    assert y2026["labels"] == "0.00" and y2027["labels"] == "1.80"
    assert report["total"]["labels"] == "1.80"
    rows = client.get("/accounting/euer/bookings.csv", headers=headers, params=YEARS)
    assert rows.status_code == 200, rows.text
    assert "Briefmarke Deutsche Post (1-1)" in rows.text
    only_2027 = client.get("/accounting/euer", headers=headers,
                           params={"start": "2027-01-01", "end": "2027-12-31", "group_by": "year"}).json()
    assert only_2027["total"]["labels"] == "1.80"  # the order itself was sold the year before
    rows = client.get("/accounting/euer/bookings.csv", headers=headers,
                      params={"start": "2027-01-01", "end": "2027-12-31"})
    assert "Briefmarke Deutsche Post (1-1)" in rows.text


def test_an_unclear_stamp_is_reported_not_counted(client, register):
    headers, _ = register()
    tid = _tenant(client, headers)
    oid = _order(tid)
    _stamp(tid, oid, 180, status="UNKNOWN")
    report = _euer(client, headers)
    assert report["total"]["labels"] == "0.00"
    assert report["checks"]["stamps_unclear"] == 1
    assert any("Briefmarkenkauf" in w for w in report["warnings"])


def test_other_sellers_stamps_do_not_count(client, register):
    headers, _ = register()
    other_headers, _ = register()
    other = _tenant(client, other_headers)
    _stamp(other, _order(other), 180)
    _stamp(other, None, 110, spare_since=SOLD)
    _tenant(client, headers)
    assert Decimal(_summary(client, headers)["shipping_labels"]) == 0
    assert _euer(client, headers)["total"]["labels"] == "0.00"
