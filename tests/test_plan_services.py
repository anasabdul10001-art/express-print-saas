"""The plan's services besides printing (plan_features.py), the watch alerts, the morning e-mail,
automatic buyer feedback and the DATEV export."""

import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, text

from app.config import settings
from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.models.order import Order
from app.models.seller_watch import (SellerDay, SellerListing, SellerListingDay, TrackedItem, TrackedItemDay,
                                     WatchedItem, WatchedSeller)
from app.models.tenant import Tenant
from app.services import alert_email_service, datev_service, feedback_service
from app.services import seller_watch_service as svc
from tests.test_site_pages import _make_superadmin

BERLIN = ZoneInfo("Europe/Berlin")
ITEM = {"title": "Kabel", "image_url": None, "item_web_url": "u", "seller": "x", "price": None,
        "currency": "EUR", "sold": 10, "available": 2, "is_group": False}


def _sql(sql, **params):
    with create_engine(settings.database_url).begin() as conn:
        return conn.execute(text(sql), params)


def _plan(name="Start", **values):
    """Puts every account on one plan with these service values."""
    fields = {"seller_watch_limit": None, "item_watch_limit": None, "tracked_search_limit": None,
              "accounting_enabled": True, **values}
    plan_id = _sql(
        "INSERT INTO plans (id, name, price_monthly, currency, features, is_active, is_recommended, display_order, "
        "seller_watch_limit, item_watch_limit, tracked_search_limit, accounting_enabled) VALUES (gen_random_uuid(), "
        ":name, 9, 'EUR', '{}', true, false, 1, :seller_watch_limit, :item_watch_limit, :tracked_search_limit, "
        ":accounting_enabled) RETURNING id", name=name, **fields).scalar()
    _sql("UPDATE tenants SET plan_id = :p", p=plan_id)
    return plan_id


def _tenant_id(client, headers):
    return client.get("/tenants/me", headers=headers).json()["id"]


def _add_seller(client, headers, name):
    with patch("app.routers.seller_watch._seller_exists", return_value=True), patch.object(svc, "start_baseline"):
        return client.post("/market-research/sellers", json={"seller": name}, headers=headers)


def _add_item(client, headers, number):
    with patch.object(svc, "read_item", return_value=ITEM), patch.object(svc, "start_item_baseline"):
        return client.post("/market-research/items", json={"item": number}, headers=headers)


def _track(client, headers, query):
    return client.post("/market-research/tracked", json={"query": query}, headers=headers)


# ---------------------------------------------------------------- plan limits

def test_the_plan_sets_how_many_sellers_products_and_searches_an_account_may_watch(client, register):
    headers, _ = register()
    _plan(seller_watch_limit=2, item_watch_limit=1, tracked_search_limit=1)

    assert _add_seller(client, headers, "s1").status_code == 201
    assert _add_seller(client, headers, "s2").status_code == 201
    full = _add_seller(client, headers, "s3")
    assert full.status_code == 409 and "Höchstens 2 Händler" in full.json()["detail"] and "Start" in full.json()["detail"]
    assert _add_seller(client, headers, "s1").status_code == 201  # already watched: no new entry

    assert _add_item(client, headers, "111111111").status_code == 201
    assert _add_item(client, headers, "222222222").status_code == 409

    assert _track(client, headers, "usb kabel").status_code == 201
    assert _track(client, headers, "usb kabel").status_code == 201  # the same search again
    assert _track(client, headers, "ladegerät").status_code == 409

    me = client.get("/tenants/me", headers=headers).json()
    assert (me["seller_watch_limit"], me["sellers_watched"]) == (2, 2)
    assert (me["item_watch_limit"], me["items_watched"]) == (1, 1)
    assert (me["tracked_search_limit"], me["searches_tracked"]) == (1, 1)
    assert me["accounting_enabled"] is True


def test_zero_means_not_included_and_no_plan_keeps_the_general_maximum(client, register):
    headers, _ = register()
    me = client.get("/tenants/me", headers=headers).json()  # no plan: the operator's own account
    assert me["seller_watch_limit"] == settings.seller_watch_max_per_tenant
    assert me["item_watch_limit"] == settings.item_watch_max_per_tenant
    assert me["tracked_search_limit"] is None
    for i in range(3):
        assert _track(client, headers, f"suche {i}").status_code == 201

    _plan(name="Free", seller_watch_limit=0)
    refused = _add_seller(client, headers, "s1")
    assert refused.status_code == 409 and "nicht enthalten" in refused.json()["detail"]

    _plan(name="Leer")  # a plan without its own watch numbers falls back to the general maximum
    with patch.object(svc.settings, "seller_watch_max_per_tenant", 1):
        assert _add_seller(client, headers, "s1").status_code == 201
        assert _add_seller(client, headers, "s2").status_code == 409


def test_accounting_pages_are_refused_when_the_plan_has_no_accounting(client, register):
    headers, _ = register()
    year = "start=2026-01-01&end=2026-12-31"
    assert client.get(f"/accounting/euer?{year}", headers=headers).status_code == 200

    _plan(name="Free", accounting_enabled=False)
    for path in (f"/accounting/euer?{year}", f"/accounting/summary?{year}", f"/accounting/eks?{year}",
                 "/accounting/ustva?year=2026&quarter=4", "/expenses"):
        refused = client.get(path, headers=headers)
        assert refused.status_code == 403, path
        assert "Buchhaltung ist in deinem Plan „Free“ nicht enthalten" in refused.json()["detail"]
    # the pricing calculator still reads the VAT setting
    assert client.get("/accounting/vat-settings", headers=headers).status_code == 200
    assert client.get("/tenants/me", headers=headers).json()["accounting_enabled"] is False


def test_the_admin_sets_the_service_limits_of_a_plan(client, register):
    headers, _ = register()
    _make_superadmin(headers, client)
    created = client.post("/admin/plans", headers=headers, json={
        "name": "Plus", "price_monthly": 19, "order_limit": 1000, "seller_watch_limit": 5, "item_watch_limit": 50,
        "tracked_search_limit": 10, "accounting_enabled": True})
    assert created.status_code == 201, created.text
    plan = created.json()
    changed = client.patch(f"/admin/plans/{plan['id']}", headers=headers,
                         json={"seller_watch_limit": 6, "accounting_enabled": False})
    assert changed.status_code == 200, changed.text
    assert changed.json()["seller_watch_limit"] == 6 and changed.json()["accounting_enabled"] is False
    kept = client.patch(f"/admin/plans/{plan['id']}", headers=headers, json={"accounting_enabled": None})
    assert kept.status_code == 200 and kept.json()["accounting_enabled"] is False

    public = {p["name"]: p for p in client.get("/plans").json()}["Plus"]
    assert (public["seller_watch_limit"], public["item_watch_limit"], public["tracked_search_limit"]) == (6, 50, 10)


# ---------------------------------------------------------------- watch alerts

def _alerts(client, headers):
    return {a["type"]: a for a in client.get("/alerts", headers=headers).json()}


def _yesterday():
    return datetime.now(BERLIN).date() - timedelta(days=1)


def test_a_price_change_of_a_watched_product_is_an_alert(client, register):
    headers, _ = register()
    other, _ = register()
    tenant_id = _tenant_id(client, headers)
    day = _yesterday()
    with SessionLocal() as db:
        db.add(WatchedItem(tenant_id=tenant_id, legacy_item_id="555"))
        db.add(TrackedItem(legacy_item_id="555", title="USB-C Kabel 2m"))
        db.add(TrackedItemDay(legacy_item_id="555", day=day - timedelta(days=1), price=Decimal("12.99")))
        db.add(TrackedItemDay(legacy_item_id="555", day=day, price=Decimal("10.99")))
        db.commit()

    alert = _alerts(client, headers)["competitor_price"]
    assert alert["items"] == ["USB-C Kabel 2m: 12,99 € → 10,99 € (-15 %)"]
    assert alert["links"] == ["market-research.html?item=555"]
    assert "competitor_price" not in _alerts(client, other)  # not watched there

    with SessionLocal() as db:  # an old change is no longer news
        db.query(TrackedItemDay).update({TrackedItemDay.day: TrackedItemDay.day - timedelta(days=5)})
        db.commit()
    assert "competitor_price" not in _alerts(client, headers)


def test_a_watched_seller_selling_a_lot_is_an_alert(client, register):
    headers, _ = register()
    tenant_id = _tenant_id(client, headers)
    day = _yesterday()
    with SessionLocal() as db:
        db.add(WatchedSeller(tenant_id=tenant_id, seller="shop1"))
        db.add(SellerDay(seller="shop1", day=day, days_covered=1, listings_count=2, sold=9))
        for item_id, title, sold in (("v1|1|0", "Ladegerät 65W", 7), ("v1|2|0", "Hülle", 2)):
            db.add(SellerListing(seller="shop1", item_id=item_id, title=title, first_seen=day, last_seen=day))
            db.add(SellerListingDay(seller="shop1", item_id=item_id, day=day, sold_delta=sold))
        db.commit()

    alert = _alerts(client, headers)["seller_spike"]
    assert alert["items"] == ["shop1: Ladegerät 65W – 7 verkauft an einem Tag"]
    assert alert["links"] == ["market-research.html?seller=shop1&listing=Ladeger%C3%A4t+65W"]


# ---------------------------------------------------------------- morning e-mail

def _price_change_for(tenant_id):
    day = _yesterday()
    with SessionLocal() as db:
        db.add(WatchedItem(tenant_id=tenant_id, legacy_item_id="777"))
        db.add(TrackedItem(legacy_item_id="777", title="Adapter"))
        db.add(TrackedItemDay(legacy_item_id="777", day=day - timedelta(days=1), price=Decimal("5.00")))
        db.add(TrackedItemDay(legacy_item_id="777", day=day, price=Decimal("4.00")))
        db.commit()


def test_the_morning_email_goes_out_once_a_day_and_only_with_alerts(client, register):
    headers, payload = register()
    quiet, _ = register()  # no alerts: no e-mail
    tenant_id = _tenant_id(client, headers)
    _price_change_for(tenant_id)
    today = datetime.now(BERLIN)
    with patch("app.services.email_service.send_alert_email") as send:
        with SessionLocal() as db:
            assert alert_email_service.run_due(db, today.replace(hour=6)) == []  # before 7:00
            first = alert_email_service.run_due(db, today.replace(hour=8))
            again = alert_email_service.run_due(db, today.replace(hour=9))
    assert [r["status"] for r in first] == ["sent"] and again == []
    send.assert_called_once()
    to, alerts, _ = send.call_args.args
    assert to == payload["email"] and [a["type"] for a in alerts] == ["competitor_price"]

    # tomorrow again; switched off: nothing
    client.patch("/tenants/me/notifications", headers=headers, json={"alert_email_enabled": False})
    with patch("app.services.email_service.send_alert_email") as send, SessionLocal() as db:
        alert_email_service.run_due(db, today.replace(hour=8) + timedelta(days=1))
    send.assert_not_called()


def test_notification_settings_are_saved(client, register):
    headers, _ = register()
    me = client.get("/tenants/me", headers=headers).json()
    assert me["alert_email_enabled"] is True and me["auto_feedback_enabled"] is False
    saved = client.patch("/tenants/me/notifications", headers=headers, json={
        "auto_feedback_enabled": True, "auto_feedback_text": "  Danke und gerne wieder!  "})
    assert saved.status_code == 200
    assert saved.json()["auto_feedback_enabled"] is True and saved.json()["auto_feedback_text"] == "Danke und gerne wieder!"
    assert client.patch("/tenants/me/notifications", headers=headers,
                        json={"auto_feedback_text": "x" * 81}).status_code == 422


# ---------------------------------------------------------------- automatic feedback

AWAITING = """<?xml version="1.0" encoding="UTF-8"?>
<GetItemsAwaitingFeedbackResponse xmlns="urn:ebay:apis:eBLBaseComponents"><Ack>Success</Ack>
<ItemsAwaitingFeedback><PaginationResult><TotalNumberOfPages>1</TotalNumberOfPages></PaginationResult>
<TransactionArray>
 <Transaction><Buyer><UserID>shipped_buyer</UserID></Buyer><Item><ItemID>100</ItemID><Title>Kabel</Title></Item><TransactionID>1</TransactionID></Transaction>
 <Transaction><Buyer><UserID>open_buyer</UserID></Buyer><Item><ItemID>101</ItemID><Title>Hülle</Title></Item><TransactionID>2</TransactionID></Transaction>
 <Transaction><Buyer><UserID>refunded_buyer</UserID></Buyer><Item><ItemID>102</ItemID><Title>Adapter</Title></Item><TransactionID>3</TransactionID></Transaction>
 <Transaction><Buyer><UserID>shipped_buyer</UserID></Buyer><Item><ItemID>103</ItemID><Title>Schon bewertet</Title></Item><TransactionID>4</TransactionID><FeedbackLeft><CommentType>Positive</CommentType></FeedbackLeft></Transaction>
 <Transaction><Item><ItemID>900</ItemID><Seller><UserID>someone_else</UserID></Seller><Title>Gekauft</Title></Item><TransactionID>9</TransactionID></Transaction>
</TransactionArray></ItemsAwaitingFeedback></GetItemsAwaitingFeedbackResponse>"""


def _feedback_seller(client, register):
    headers, _ = register()
    tenant_id = _tenant_id(client, headers)
    with SessionLocal() as db:
        account = EbayAccount(tenant_id=tenant_id, ebay_user_id="myshop", status="CONNECTED", environment="PRODUCTION")
        db.add(account)
        db.flush()
        for buyer, status, payment in (("Shipped_Buyer", "shipped", None), ("open_buyer", "new", None),
                                       ("refunded_buyer", "shipped", "FULLY_REFUNDED")):
            db.add(Order(tenant_id=tenant_id, ebay_account_id=account.id, buyer_username=buyer, status=status,
                         ebay_payment_status=payment, external_order_ref=f"ref-{buyer}"))
        db.commit()
    return headers, tenant_id


def _fake_trading(calls):
    def trading(account, token, call, body):
        calls.append((call, body))
        if call == "GetItemsAwaitingFeedback":
            return ET.fromstring(AWAITING)
        return ET.fromstring('<LeaveFeedbackResponse xmlns="urn:ebay:apis:eBLBaseComponents"><Ack>Success</Ack>'
                             "</LeaveFeedbackResponse>")
    return trading


def test_only_buyers_of_shipped_unrefunded_orders_get_positive_feedback(client, register):
    headers, tenant_id = _feedback_seller(client, register)
    calls = []
    with patch("app.services.ebay_oauth_service.get_valid_access_token", return_value="tok"), \
            patch("app.services.ebay_extras_service._trading", side_effect=_fake_trading(calls)):
        preview = client.get("/ebay/feedback/preview", headers=headers).json()
        assert preview == [{"account": "myshop", "due": [{"buyer": "shipped_buyer", "title": "Kabel"}]}]
        assert not [c for c in calls if c[0] == "LeaveFeedback"]  # the preview only reads

        assert client.post("/ebay/feedback/run", headers=headers).status_code == 400  # switched off
        client.patch("/tenants/me/notifications", headers=headers,
                     json={"auto_feedback_enabled": True, "auto_feedback_text": "Danke & gerne wieder!"})
        feedback_service._last_run.clear()
        with SessionLocal() as db:
            results = feedback_service.run_due(db)
    assert results[0]["left"] == 1 and results[0]["failed"] == 0
    left = [body for call, body in calls if call == "LeaveFeedback"]
    assert len(left) == 1
    assert "<ItemID>100</ItemID>" in left[0] and "<TransactionID>1</TransactionID>" in left[0]
    assert "<TargetUser>shipped_buyer</TargetUser>" in left[0] and "<CommentType>Positive</CommentType>" in left[0]
    assert "<CommentText>Danke &amp; gerne wieder!</CommentText>" in left[0]


def test_feedback_is_not_tried_for_accounts_that_did_not_switch_it_on(client, register):
    _feedback_seller(client, register)
    feedback_service._last_run.clear()
    with patch("app.services.ebay_extras_service._trading") as trading, SessionLocal() as db:
        assert feedback_service.run_due(db) == []
    trading.assert_not_called()


# ---------------------------------------------------------------- DATEV

def test_datev_file_has_the_extf_header_and_one_line_per_booking():
    rows = [
        {"day": date(2026, 3, 5), "kind": "sales", "amount": Decimal("19.99"), "text": "12-34567-89012", "source": None},
        {"day": date(2026, 3, 6), "kind": "labels", "amount": Decimal("4.89"), "text": "DHL Paket", "source": None},
        {"day": date(2026, 3, 7), "kind": "refunds", "amount": Decimal("5.00"), "text": "12-34567-89012", "source": None},
    ]
    content = datev_service.build(rows, date(2026, 1, 1), date(2026, 12, 31), "kleinunternehmer", 12345, 678,
                                  now=datetime(2026, 12, 13, 10, 0, 0))
    lines = content.decode("cp1252").split("\r\n")
    header = lines[0].split(";")
    assert header[:5] == ['"EXTF"', "700", "21", '"Buchungsstapel"', "13"]
    assert header[10:16] == ["12345", "678", "20260101", "4", "20260101", "20261231"]
    assert header[26] == '"03"'
    assert lines[1].startswith('"Umsatz (ohne Soll/Haben-Kz)";"Soll/Haben-Kennzeichen"')
    sale, label, refund = (line.split(";") for line in lines[2:5])
    assert sale[:2] == ["19,99", '"S"'] and sale[6:10] == ["1200", "8195", "", "0503"]
    assert sale[10] == '"12-34567-89012"'
    assert label[:2] == ["4,89", '"H"'] and label[7] == "4730"
    assert refund[:2] == ["5,00", '"H"'] and refund[7] == "8195"
    regular = datev_service.build(rows[:1], date(2026, 1, 1), date(2026, 12, 31), "regelbesteuert", 1001, 1)
    assert regular.decode("cp1252").split("\r\n")[2].split(";")[7] == "8400"


def test_datev_download_from_the_accounting_page(client, register):
    headers, _ = register()
    assert client.post("/expenses", headers=headers, json={"description": "Internet", "amount": 30,
                                                            "expense_date": "2026-11-10",
                                                            "category": "Internet"}).status_code == 201
    r = client.get("/accounting/euer/datev.csv?start=2026-01-01&end=2026-12-31&berater=20000&mandant=5",
                   headers=headers)
    assert r.status_code == 200 and "EXTF_Buchungsstapel" in r.headers["content-disposition"]
    lines = r.content.decode("cp1252").split("\r\n")
    assert lines[0].split(";")[10:12] == ["20000", "5"]
    assert any(line.startswith('30,00;"H"') and ";4900;" in line for line in lines[2:])
    assert client.get("/accounting/euer/datev.csv?start=2025-12-01&end=2026-01-31",
                      headers=headers).status_code == 400  # one year per file
