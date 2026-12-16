"""eBay "item not received" inquiries: status, deadline, the order behind them, and the bell."""

import uuid
from datetime import datetime, timedelta, timezone

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.models.ebay_inquiry import EbayInquiry
from app.models.order import Order
from app.services import alerts_service, ebay_deletion_service, ebay_extras_service, ebay_inquiry_service as service
from tests.test_ebay_returns import REF, _iso, _Resp, shop  # noqa: F401  (shop is a fixture)
from tests.test_print_jobs import _make_order, _make_product


def _member(inquiry_id=5391877842, status="WAITING_SELLER_RESPONSE", **changes):
    return {"inquiryId": inquiry_id, "inquiryStatusEnum": status, "buyer": "Buyer-1", "seller": "shop",
            "itemId": 920131841385, "transactionId": 1, "claimAmount": {"value": 7.44, "currency": "EUR"},
            "creationDate": {"value": _iso(1)}, "respondByDate": {"value": _iso(72)}, **changes}


def _ebay(monkeypatch, *members, code=200):
    calls, members = [], list(members)

    def get(url, headers=None, params=None, timeout=None):
        if "inquiry/search" in url:
            calls.append((params, headers))
            return _Resp(code, {"members": members})
        return _Resp(200, {})

    monkeypatch.setattr(service.httpx, "get", get)
    monkeypatch.setattr(ebay_extras_service.ebay_oauth_service, "get_valid_access_token", lambda a, d: "tok")
    return calls, members


def _fetch(client, shop):  # noqa: F811
    out = client.get("/ebay/cases", headers=shop[0]).json()
    return [i for i in out["items"] if i["type"] == "inquiry"], out["errors"]


def _rows():
    with SessionLocal() as db:
        return db.query(EbayInquiry).all()


def _alerts(tenant_id, **kw):
    with SessionLocal() as db:
        return [a for a in alerts_service.build_alerts(db, tenant_id, **kw) if a["type"] == "inquiry_due"]


def test_status_deadline_and_order_are_shown(client, shop, monkeypatch):  # noqa: F811
    calls, members = _ebay(monkeypatch, _member(1, "CLOSED"), _member(2, "WAITING_BUYER_RESPONSE"), _member())
    items, errors = _fetch(client, shop)
    assert errors == [] and [i["id"] for i in items] == ["5391877842", "2", "1"]
    first, buyer, closed = items
    assert first["status"] == "Wartet auf deine Antwort" and first["waiting"] and first["open"] and first["respond_by"]
    assert first["amount"] == "7.44" and first["order_ref"] == REF and first["order_id"] == shop[1]
    assert buyer["open"] and not buyer["waiting"] and buyer["respond_by"] is None  # the buyer's deadline, not ours
    assert not closed["open"] and closed["status"] == "Abgeschlossen"
    assert calls[0][0]["inquiry_creation_date_range_from"] and calls[0][1]["Authorization"] == "IAF tok"
    assert [r.inquiry_id for r in _rows()] == ["5391877842"]
    members[:] = [_member(status="CLOSED")]
    _fetch(client, shop)
    assert _rows() == []


def test_unknown_or_escalated_status_stays_visible(client, shop, monkeypatch):  # noqa: F811
    _ebay(monkeypatch, _member(1, "CLOSED_WITH_ESCALATION"), _member(2, None), _member(3, "OPEN", respondByDate=None))
    items = {i["id"]: i for i in _fetch(client, shop)[0]}
    assert items["1"]["open"] and items["1"]["status"] == "An eBay übergeben"
    assert items["2"]["open"] and "unbekannt" in items["2"]["status"]
    assert items["3"]["waiting"] and [r.inquiry_id for r in _rows()] == ["3"]
    (alert,) = _alerts(shop[3])
    assert alert["severity"] == "warning" and alert["items"] == [f"{REF}: Artikel nicht erhalten, bitte antworten"]


def test_own_purchases_are_left_out(client, shop, monkeypatch):  # noqa: F811
    _ebay(monkeypatch, _member(buyer="SHOP", seller="someone"))
    assert _fetch(client, shop) == ([], []) and _rows() == []


def test_the_order_is_only_linked_without_doubt(client, shop, monkeypatch):  # noqa: F811
    second = _make_order(client, shop[0], _make_product(client, shop[0], sku="920131841385"))["id"]
    with SessionLocal() as db:
        order = db.get(Order, uuid.UUID(second))
        order.ebay_account_id, order.buyer_username, order.external_order_ref = uuid.UUID(shop[2]), "buyer-1", "R2"
        db.get(EbayAccount, uuid.UUID(shop[2])).status = "CONNECTED"  # the stock push found no real token
        db.commit()
    _, members = _ebay(monkeypatch, _member())
    assert _fetch(client, shop)[0][0]["order_ref"] == "R2"  # two orders of this buyer, one with the item
    members[:] = [_member(itemId=1)]
    assert _fetch(client, shop)[0][0]["order_ref"] is None
    members[:] = [_member(buyer="nobody")]
    assert _fetch(client, shop)[0][0]["order_id"] is None


def test_the_bell_learns_about_inquiries_in_the_background(client, shop, monkeypatch):  # noqa: F811
    calls, _ = _ebay(monkeypatch, _member())
    service._checked.clear()
    with SessionLocal() as db:
        service.run_due(db)
        service.run_due(db)
    assert len(calls) == 1
    (alert,) = _alerts(shop[3])
    assert alert["severity"] == "warning" and alert["items"][0].startswith(f"{REF}: Artikel nicht erhalten, bitte antworten bis ")
    assert alert["links"] == ["ebay-tools.html?tab=cases&inquiry=5391877842"]
    assert _alerts(shop[3], now=datetime.now(timezone.utc) + timedelta(hours=30))[0]["severity"] == "critical"
    with SessionLocal() as db:
        db.query(EbayAccount).update({EbayAccount.status: "ERROR"})
        db.commit()
    assert _alerts(shop[3]) == []


def test_an_ebay_error_is_shown_and_keeps_the_stored_inquiry(client, shop, monkeypatch):  # noqa: F811
    _ebay(monkeypatch, _member())
    _fetch(client, shop)
    _ebay(monkeypatch, code=403)
    items, errors = _fetch(client, shop)
    assert items == [] and "403" in errors[0] and len(_rows()) == 1
    service._checked.clear()
    with SessionLocal() as db:
        service.run_due(db)
    assert len(_rows()) == 1


def test_buyer_deletion_removes_the_inquiry(client, shop, monkeypatch):  # noqa: F811
    _ebay(monkeypatch, _member())
    _fetch(client, shop)
    with SessionLocal() as db:
        ebay_deletion_service.delete_user_data("buyer-1", None, db)
    assert _rows() == []
