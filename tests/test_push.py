"""PWA push notifications: subscribe/unsubscribe, tenant isolation, sending
with a mocked push service, dead-subscription cleanup and the buyer-message
watcher seeding. No real push service is ever contacted."""

from datetime import datetime, timedelta, timezone

from app.database import SessionLocal
from app.models.push import PushSeenMessage, PushSubscription
from app.services import push_service

SUB = {"endpoint": "https://push.example.com/sub/1",
       "p256dh": "p256dh-key-0123456789", "auth": "auth-secret-0123"}


def _subscribe(client, headers, **overrides):
    payload = dict(SUB, **overrides)
    response = client.post("/push/subscribe", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return payload


def test_subscribe_and_unsubscribe(client, register):
    headers, _ = register()
    _subscribe(client, headers)
    with SessionLocal() as db:
        rows = db.query(PushSubscription).all()
        assert len(rows) == 1
        assert rows[0].endpoint == SUB["endpoint"]
    response = client.request("DELETE", "/push/subscribe",
                              json={"endpoint": SUB["endpoint"]}, headers=headers)
    assert response.json() == {"unsubscribed": True}
    with SessionLocal() as db:
        assert db.query(PushSubscription).count() == 0


def test_subscribe_requires_https_and_auth(client, register):
    headers, _ = register()
    response = client.post("/push/subscribe", headers=headers,
                           json=dict(SUB, endpoint="http://push.example.com/x"))
    assert response.status_code == 422
    assert client.post("/push/subscribe", json=SUB).status_code in (401, 403)
    assert client.get("/push/vapid-public-key").status_code in (401, 403)


def test_vapid_key_is_stable_and_public_only(client, register):
    headers, _ = register()
    first = client.get("/push/vapid-public-key", headers=headers).json()["public_key"]
    second = client.get("/push/vapid-public-key", headers=headers).json()["public_key"]
    assert first == second and len(first) > 80
    assert "PRIVATE" not in first


def test_notify_only_own_tenant_and_dead_subscription_removed(client, register, monkeypatch):
    headers_a, _ = register()
    headers_b, _ = register()
    _subscribe(client, headers_a)
    _subscribe(client, headers_b, endpoint="https://push.example.com/sub/2")
    with SessionLocal() as db:
        tenant_a = db.query(PushSubscription).filter(
            PushSubscription.endpoint == SUB["endpoint"]).one().tenant_id

    calls = []

    def fake_send(subscription, payload, private_pem):
        calls.append((subscription.endpoint, payload))
        return 410 if subscription.endpoint.endswith("/1") else 201

    monkeypatch.setattr(push_service, "_send", fake_send)
    with SessionLocal() as db:
        sent = push_service.notify_tenant(db, tenant_a, "Titel", "Text",
                                          "/app/orders.html", "new-order")
    assert sent == 0  # the only device of tenant A was dead (410)
    assert [c[0] for c in calls] == [SUB["endpoint"]]  # tenant B never touched
    assert "Titel" in calls[0][1] and "/app/orders.html" in calls[0][1]
    with SessionLocal() as db:
        remaining = [r.endpoint for r in db.query(PushSubscription).all()]
        assert remaining == ["https://push.example.com/sub/2"]


def test_notify_new_orders_text_and_test_endpoint(client, register, monkeypatch):
    headers, _ = register()
    _subscribe(client, headers)
    payloads = []
    monkeypatch.setattr(push_service, "_send",
                        lambda sub, payload, pem: payloads.append(payload) or 201)
    response = client.post("/push/test", headers=headers)
    assert response.json() == {"sent": 1}
    assert "Benachrichtigungen sind aktiv" in payloads[0]
    with SessionLocal() as db:
        tenant_id = db.query(PushSubscription).one().tenant_id
        push_service.notify_new_orders(db, tenant_id, 3)
        push_service.notify_new_orders(db, tenant_id, 0)
        push_service.notify_print_failed(db, tenant_id)
    assert "3 neue Bestellungen" in payloads[1]
    assert "Druck fehlgeschlagen" in payloads[2]
    assert len(payloads) == 3


def test_buyer_message_watch_seeds_then_notifies(client, register, monkeypatch):
    from app.models.ebay_account import EbayAccount
    from app.models.tenant import Tenant
    from app.services import auto_ack_service, ebay_oauth_service

    headers, _ = register()
    _subscribe(client, headers)
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        tenant_id = db.query(PushSubscription).one().tenant_id
        account = EbayAccount(tenant_id=tenant_id, ebay_user_id="seller1",
                              environment="PRODUCTION", status="CONNECTED")
        db.add(account)
        db.commit()
        account_id = account.id

    heads = [{"id": "m1", "sender": "buyer1", "received": now - timedelta(hours=2),
              "subject": "Frage"}]
    monkeypatch.setattr(ebay_oauth_service, "get_valid_access_token",
                        lambda account, db: "token")
    monkeypatch.setattr(auto_ack_service, "_new_headers",
                        lambda account, token, since, now: list(heads))
    sent = []
    monkeypatch.setattr(push_service, "_send",
                        lambda sub, payload, pem: sent.append(payload) or 201)

    with SessionLocal() as db:
        # First watch only seeds: the old message must not notify.
        assert push_service.watch_buyer_messages(db, now=now) == 0
        assert db.query(PushSeenMessage).count() == 1
    heads.append({"id": "m2", "sender": "buyer2", "received": now, "subject": "Hallo"})
    heads.append({"id": "m3", "sender": "eBay", "received": now, "subject": "Notice"})
    with SessionLocal() as db:
        assert push_service.watch_buyer_messages(db, now=now) == 1
        assert db.query(PushSeenMessage).count() == 2  # eBay's own notice ignored
    assert len(sent) == 1 and "Neue Kundennachricht" in sent[0]
    assert "buyer2" not in sent[0]  # no customer data in the notification


def test_app_icons_and_manifest(client):
    for name in ("icon-192.png", "icon-512.png", "icon-maskable-512.png"):
        response = client.get(f"/pwa/{name}")
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert client.get("/pwa/nope.png").status_code == 404
    manifest = client.get("/manifest.webmanifest").json()
    assert manifest["name"] == "NettoDesk" and manifest["display"] == "standalone"
    assert {i["sizes"] for i in manifest["icons"]} == {"192x192", "512x512"}
    sw = client.get("/sw.js")
    assert sw.status_code == 200 and "addEventListener(\"push\"" in sw.text
