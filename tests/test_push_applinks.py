"""FCM push (native app) + app-link verification files.

No network and no real Firebase: FCM HTTP is faked with MockTransport
and the service account is a throwaway RSA key generated here. Without
FCM_PROJECT_ID / FCM_SERVICE_ACCOUNT_JSON the service is safely
disabled and registration answers push_configured: false honestly -
that is the production state until the env is set on Render.
"""

import base64
import json

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.database import SessionLocal
from app.models.push import PushSubscription
from app.models.push_device import PushDeviceToken
from app.models.user import User
from app.services import fcm_service, push_service

DEBUG_FINGERPRINT = (
    "8C:9B:49:E5:7C:F0:67:C1:21:E2:74:8D:6F:13:69:B6:"
    "94:EF:60:28:FF:C7:1E:58:75:2D:8F:13:9C:E0:C6:33"
)


@pytest.fixture(autouse=True)
def _no_fcm_env(monkeypatch):
    for name in ("FCM_PROJECT_ID", "FCM_SERVICE_ACCOUNT_JSON",
                 "FCM_SERVICE_ACCOUNT_FILE"):
        monkeypatch.delenv(name, raising=False)
    fcm_service._access_token_cache.update(token=None, expires_at=0.0)
    yield
    fcm_service._access_token_cache.update(token=None, expires_at=0.0)


@pytest.fixture()
def db_user(register):
    """(auth_headers, session, user) for a freshly registered tenant."""
    headers, payload = register()
    session = SessionLocal()
    user = session.query(User).filter(User.email == payload["email"]).one()
    yield headers, session, user
    session.close()


@pytest.fixture()
def fcm_env(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    account = {
        "project_id": "nettodesk-test",
        "client_email": "fcm@nettodesk-test.iam.gserviceaccount.com",
        "private_key": pem,
    }
    monkeypatch.setenv("FCM_PROJECT_ID", "nettodesk-test")
    monkeypatch.setenv("FCM_SERVICE_ACCOUNT_JSON", json.dumps(account))
    return account


def fake_fcm_client(sent, *, unregistered_tokens=()):
    def handler(request):
        if "oauth2.googleapis.com" in str(request.url):
            return httpx.Response(200, json={
                "access_token": "test-access-token", "expires_in": 3600})
        payload = json.loads(request.content)
        sent.append((str(request.url), request.headers.get("authorization"),
                     payload))
        token = payload["message"].get("fid") or payload["message"]["token"]
        if token in unregistered_tokens:
            return httpx.Response(404, json={"error": {"details": [
                {"errorCode": "UNREGISTERED"}]}})
        return httpx.Response(200, json={"name": "projects/x/messages/1"})

    return httpx.Client(transport=httpx.MockTransport(handler))


# --- device-token endpoints ---------------------------------------------------


def test_register_and_unregister_device_token(client, db_user):
    headers, session, user = db_user
    body = {"token": "fcm-token-1234567890", "platform": "android",
            "app_version": "0.3.0"}
    response = client.post("/push/device-token", json=body, headers=headers)
    assert response.status_code == 201, response.text
    # Honest: registered, but sending is not configured yet.
    assert response.json()["push_configured"] is False
    row = session.query(PushDeviceToken).one()
    assert (row.platform, row.app_version) == ("android", "0.3.0")
    assert row.user_id == user.id and row.tenant_id == user.tenant_id

    # Re-registering the same device updates instead of duplicating.
    assert client.post("/push/device-token", json=body,
                       headers=headers).status_code == 201
    assert session.query(PushDeviceToken).count() == 1

    response = client.request(
        "DELETE", "/push/device-token", json={"token": body["token"]},
        headers=headers)
    assert response.json() == {"unregistered": True}
    assert session.query(PushDeviceToken).count() == 0


def test_register_rejects_bad_platform_and_anonymous(client, db_user):
    headers, _session, _user = db_user
    response = client.post("/push/device-token", headers=headers, json={
        "token": "fcm-token-1234567890", "platform": "windows"})
    assert response.status_code == 422
    response = client.post("/push/device-token", json={
        "token": "fcm-token-1234567890", "platform": "android"})
    assert response.status_code == 401


# --- sending ------------------------------------------------------------------


def test_disabled_without_env_never_sends(db_user):
    _headers, session, user = db_user
    fcm_service.register_token(session, user, "fcm-token-1234567890",
                               "android", "0.3.0")
    assert fcm_service.is_configured() is False
    assert fcm_service.notify_new_orders(session, user.tenant_id, 1) == 0
    assert fcm_service.notify_print_failed(session, user.tenant_id) == 0
    # The shared entry point stays safe too (no web subscription either).
    assert push_service.notify_tenant(
        session, user.tenant_id, "T", "B", "/app/orders.html",
        "new-order") == 0


def test_notify_tenant_fans_out_to_fcm_without_web_subscription(
        db_user, monkeypatch):
    """A tenant with only the native app must still be notified: the
    web-push early return must not swallow the FCM count."""
    _headers, session, user = db_user
    calls = []
    monkeypatch.setattr(
        fcm_service, "notify_tenant",
        lambda db, tenant_id, title, body, url, tag:
            calls.append((tenant_id, tag)) or 2)
    sent = push_service.notify_tenant(
        session, user.tenant_id, "T", "B", "/app/orders.html", "new-order")
    assert sent == 2
    assert calls == [(user.tenant_id, "new-order")]


def test_notify_tenant_adds_web_and_fcm_counts(db_user, monkeypatch):
    _headers, session, user = db_user
    session.add(PushSubscription(
        tenant_id=user.tenant_id, user_id=user.id,
        endpoint="https://push.example/sub-1", p256dh="p" * 20, auth="a" * 10))
    session.commit()
    monkeypatch.setattr(push_service, "vapid_keys",
                        lambda db: ("public", "private-pem"))
    monkeypatch.setattr(push_service, "_send", lambda *args: 201)
    monkeypatch.setattr(fcm_service, "notify_tenant",
                        lambda *args: 1)
    sent = push_service.notify_tenant(
        session, user.tenant_id, "T", "B", "/app/orders.html", "new-order")
    assert sent == 2


def test_notify_new_order_sends_fcm_v1_payload(db_user, fcm_env):
    _headers, session, user = db_user
    fcm_service.register_token(session, user, "fcm-token-1234567890",
                               "android", "0.3.0")
    sent = []
    count = fcm_service.notify_tenant(
        session, user.tenant_id, "NettoDesk: Neue Bestellung",
        "Eine neue Bestellung ist eingegangen.", "/app/orders.html",
        "new-order", client=fake_fcm_client(sent))
    assert count == 1
    url, auth, payload = sent[0]
    assert url == ("https://fcm.googleapis.com/v1/projects/"
                   "nettodesk-test/messages:send")
    assert auth == "Bearer test-access-token"
    message = payload["message"]
    # Current registration is a Firebase Installation ID -> `fid` target.
    assert message["fid"] == "fcm-token-1234567890"
    assert "token" not in message
    assert message["notification"]["title"] == "NettoDesk: Neue Bestellung"
    assert message["data"] == {"type": "new_order", "section": "orders",
                                "url": "/app/orders.html", "tag": "new-order"}
    assert message["android"]["notification"]["channel_id"] == \
        "nettodesk_default"


def test_event_routes(db_user, fcm_env):
    _headers, session, user = db_user
    fcm_service.register_token(session, user, "fcm-token-1234567890",
                               "ios", "0.3.0")
    sent = []
    fake = fake_fcm_client(sent)
    for tag in ("buyer-message", "print-failed"):
        fcm_service.notify_tenant(session, user.tenant_id, "T", "B", "/x",
                                  tag, client=fake)
    sections = [p["message"]["data"]["section"] for _, _, p in sent]
    assert sections == ["messages", "alerts"]


def test_unregistered_token_is_deleted(db_user, fcm_env):
    _headers, session, user = db_user
    fcm_service.register_token(session, user, "dead-token-1234567890",
                               "android", "0.3.0")
    fcm_service.register_token(session, user, "live-token-1234567890",
                               "android", "0.3.0")
    sent = []
    count = fcm_service.notify_tenant(
        session, user.tenant_id, "T", "B", "/app/orders.html", "new-order",
        client=fake_fcm_client(sent, unregistered_tokens={
            "dead-token-1234567890"}))
    assert count == 1
    remaining = [r.token for r in session.query(PushDeviceToken).all()]
    assert remaining == ["live-token-1234567890"]


def test_signed_jwt_shape(fcm_env):
    jwt = fcm_service._signed_jwt(fcm_env, 1_700_000_000)
    header, claims, _signature = jwt.split(".")
    pad = lambda s: s + "=" * (-len(s) % 4)  # noqa: E731
    assert json.loads(base64.urlsafe_b64decode(pad(header)))["alg"] == "RS256"
    decoded = json.loads(base64.urlsafe_b64decode(pad(claims)))
    assert decoded["scope"] == fcm_service.FCM_SCOPE
    assert decoded["iss"] == fcm_env["client_email"]


# --- app-link verification files (served by the frontend mount) ---------------


def test_assetlinks_served_with_current_fingerprint(client):
    response = client.get("/.well-known/assetlinks.json")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    data = response.json()
    target = data[0]["target"]
    assert data[0]["relation"] == ["delegate_permission/common.handle_all_urls"]
    assert target["package_name"] == "de.nettodesk.app"
    # Current debug keystore fingerprint; release + Play App Signing
    # fingerprints are added to this list before the Play release.
    assert DEBUG_FINGERPRINT in target["sha256_cert_fingerprints"]


def test_apple_app_site_association_served_as_json_reset_pages_only(client):
    response = client.get("/.well-known/apple-app-site-association")
    assert response.status_code == 200
    # No extension: iOS requires application/json, not octet-stream.
    assert response.headers["content-type"].startswith("application/json")
    detail = response.json()["applinks"]["details"][0]
    # TEAMID placeholder until the Apple Developer account exists.
    assert detail["appIDs"][0].endswith(".de.nettodesk.nettodeskApp")
    paths = [c["/"] for c in detail["components"]]
    assert paths == ["/reset-password.html", "/reset-password"]
