"""Automatic acknowledgement of new buyer messages (auto_ack_service.py)."""

import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

from app.database import SessionLocal
from app.models.auto_ack import EbayAutoAck
from app.models.ebay_account import EbayAccount
from app.models.tenant import Tenant
from app.services import auto_ack_service, ebay_extras_service

NOW = datetime.now(timezone.utc).replace(microsecond=0)
XMLNS = 'xmlns="urn:ebay:apis:eBLBaseComponents"'


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _setup(register, client, monkeypatch, since):
    headers, _ = register()
    tid = client.get("/auth/me", headers=headers).json()["tenant_id"]
    with SessionLocal() as db:
        account_id = uuid.uuid4()
        account = EbayAccount(id=account_id, tenant_id=tid, environment="PRODUCTION", status="CONNECTED",
                              ebay_user_id="myshop")
        db.add(account)
        tenant = db.get(Tenant, uuid.UUID(tid))
        tenant.auto_ack_enabled, tenant.auto_ack_since = True, since
        db.commit()
    monkeypatch.setattr(auto_ack_service.ebay_oauth_service, "get_valid_access_token", lambda a, d: "t")
    return headers, tid, account_id


class FakeEbay:
    """Answers GetMyMessages from a list of messages and records AddMemberMessageRTQ calls."""

    def __init__(self, messages, fail_rtq=False, seller="myshop"):
        self.messages, self.fail_rtq, self.seller, self.sent = messages, fail_rtq, seller, []

    def __call__(self, account, token, call, body):
        if call == "AddMemberMessageRTQ":
            if self.fail_rtq:
                raise ValueError("eBay error: not allowed")
            self.sent.append(body)
            return ET.fromstring(f"<R {XMLNS}><Ack>Success</Ack></R>")
        if call == "GetItem":
            if self.seller is None:
                raise ValueError("eBay error: item not found")
            return ET.fromstring(f"<R {XMLNS}><Item><Seller><UserID>{self.seller}</UserID></Seller></Item></R>")
        assert call == "GetMyMessages"
        if "ReturnHeaders" in body:
            parts = [f"<Message><MessageID>{m['id']}</MessageID><Sender>{m['sender']}</Sender>"
                     f"<ReceiveDate>{_iso(m['received'])}</ReceiveDate><Subject>Frage</Subject></Message>"
                     for m in self.messages]
        else:
            parts = [f"<Message><MessageID>{m['id']}</MessageID>"
                     + (f"<ExternalMessageID>{m['ext']}</ExternalMessageID>" if m.get("ext") else "")
                     + f"<ItemID>111</ItemID><Replied>{'true' if m.get('replied') else 'false'}</Replied></Message>"
                     for m in self.messages if f"<MessageID>{m['id']}</MessageID>" in body]
        return ET.fromstring(f"<R {XMLNS}><Messages>{''.join(parts)}</Messages></R>")


def _run(tid):
    with SessionLocal() as db:
        account = db.query(EbayAccount).filter(EbayAccount.tenant_id == uuid.UUID(tid)).one()
        return auto_ack_service.acknowledge(account, db.get(Tenant, uuid.UUID(tid)), db, now=NOW)


def _rows(tid):
    with SessionLocal() as db:
        return {r.message_id: (r.status, r.detail) for r in
                db.query(EbayAutoAck).filter(EbayAutoAck.tenant_id == uuid.UUID(tid))}


def test_switching_on_starts_from_now_and_keeps_the_text(register, client):
    headers, _ = register()
    out = client.patch("/tenants/me/notifications", headers=headers,
                       json={"auto_ack_enabled": True, "auto_ack_text": "  Danke, wir melden uns.  "}).json()
    assert out["auto_ack_enabled"] is True and out["auto_ack_text"] == "Danke, wir melden uns."
    since = datetime.fromisoformat(out["auto_ack_since"])
    assert abs((datetime.now(timezone.utc) - since).total_seconds()) < 60
    # saving again while it is on does not move the start
    again = client.patch("/tenants/me/notifications", headers=headers, json={"auto_ack_enabled": True}).json()
    assert again["auto_ack_since"] == out["auto_ack_since"]
    assert client.patch("/tenants/me/notifications", headers=headers,
                        json={"auto_ack_text": "x" * 1001}).status_code == 422


def test_only_new_buyer_questions_get_one_confirmation(register, client, monkeypatch):
    since = NOW - timedelta(hours=2)
    headers, tid, _ = _setup(register, client, monkeypatch, since)
    fake = FakeEbay([
        {"id": "1", "sender": "olduser", "received": since - timedelta(minutes=5), "ext": "e1"},  # before switching on
        {"id": "2", "sender": "eBay", "received": NOW - timedelta(minutes=50), "ext": "e2"},       # eBay itself
        {"id": "3", "sender": "buyer1", "received": NOW - timedelta(minutes=40), "ext": "e3"},    # answered
        {"id": "4", "sender": "buyer1", "received": NOW - timedelta(minutes=30), "ext": "e4"},    # same buyer again
        {"id": "5", "sender": "buyer2", "received": NOW - timedelta(minutes=20), "ext": "e5", "replied": True},
        {"id": "6", "sender": "buyer3", "received": NOW - timedelta(minutes=10)},                 # no reply possible
        {"id": "7", "sender": "buyer4", "received": NOW - timedelta(minutes=5), "ext": "e7"},     # answered
    ])
    monkeypatch.setattr(ebay_extras_service, "_trading", fake)
    with SessionLocal() as db:
        tenant = db.get(Tenant, uuid.UUID(tid))
        tenant.auto_ack_text = "Danke <3 & bis bald"
        db.commit()

    assert _run(tid) == {"sent": 2, "failed": 0, "skipped": 3}
    assert len(fake.sent) == 2
    assert "<ParentMessageID>e3</ParentMessageID>" in fake.sent[0] and "<RecipientID>buyer1</RecipientID>" in fake.sent[0]
    assert "<ItemID>111</ItemID>" in fake.sent[0] and "Danke &lt;3 &amp; bis bald" in fake.sent[0]
    assert "<DisplayToPublic>false</DisplayToPublic>" in fake.sent[0]
    rows = _rows(tid)
    assert {k: v[0] for k, v in rows.items()} == {"3": "sent", "4": "skipped", "5": "skipped", "6": "skipped", "7": "sent"}
    assert "24 Stunden" in rows["4"][1] and rows["5"][1] == "bereits beantwortet"

    # the next run answers nothing twice
    assert _run(tid) == {"sent": 0, "failed": 0, "skipped": 0}
    assert len(fake.sent) == 2

    # the messages list shows which ones were confirmed
    monkeypatch.setattr(ebay_extras_service, "messages", lambda a, d: [
        {"id": "3", "sender": "buyer1", "text": "Hallo"}, {"id": "9", "sender": "x", "text": "Hi"}])
    items = client.get("/ebay/messages", headers=headers).json()["items"]
    assert [m["auto_ack"] for m in items] == ["sent", None]
    log = client.get("/ebay/auto-ack/log", headers=headers).json()
    assert len(log["items"]) == 5 and log["default_text"] == auto_ack_service.DEFAULT_TEXT


def test_no_confirmation_to_a_seller_this_account_bought_from(register, client, monkeypatch):
    _, tid, _ = _setup(register, client, monkeypatch, NOW - timedelta(hours=1))
    fake = FakeEbay([{"id": "1", "sender": "shop2", "received": NOW - timedelta(minutes=9), "ext": "e1"},
                     {"id": "2", "sender": "buyer", "received": NOW - timedelta(minutes=5), "ext": "e2"}], seller="Shop2")
    monkeypatch.setattr(ebay_extras_service, "_trading", fake)
    assert _run(tid) == {"sent": 1, "failed": 0, "skipped": 1}
    assert "<RecipientID>buyer</RecipientID>" in fake.sent[0] and "eigener Einkauf" in _rows(tid)["1"][1]


def test_a_buyer_is_confirmed_when_ebay_does_not_name_the_seller(register, client, monkeypatch):
    _, tid, _ = _setup(register, client, monkeypatch, NOW - timedelta(hours=1))
    fake = FakeEbay([{"id": "1", "sender": "buyer", "received": NOW - timedelta(minutes=5), "ext": "e1"}], seller=None)
    monkeypatch.setattr(ebay_extras_service, "_trading", fake)
    assert _run(tid) == {"sent": 1, "failed": 0, "skipped": 0}


def test_a_refused_reply_is_logged_and_not_retried(register, client, monkeypatch):
    since = NOW - timedelta(hours=1)
    _, tid, _ = _setup(register, client, monkeypatch, since)
    fake = FakeEbay([{"id": "1", "sender": "buyer", "received": NOW - timedelta(minutes=5), "ext": "e1"}], fail_rtq=True)
    monkeypatch.setattr(ebay_extras_service, "_trading", fake)
    assert _run(tid) == {"sent": 0, "failed": 1, "skipped": 0}
    assert _rows(tid)["1"][0] == "failed" and "not allowed" in _rows(tid)["1"][1]
    fake.fail_rtq = False
    assert _run(tid) == {"sent": 0, "failed": 0, "skipped": 0}
    assert fake.sent == []


def test_run_due_only_for_tenants_that_switched_it_on(register, client, monkeypatch):
    _, tid, _ = _setup(register, client, monkeypatch, NOW - timedelta(hours=1))
    with SessionLocal() as db:
        db.get(Tenant, uuid.UUID(tid)).auto_ack_enabled = False
        db.commit()
    calls = []
    monkeypatch.setattr(auto_ack_service, "acknowledge", lambda *a, **k: calls.append(a) or {})
    with SessionLocal() as db:
        auto_ack_service.run_due(db)
    assert all(str(a[1].id) != tid for a in calls)
