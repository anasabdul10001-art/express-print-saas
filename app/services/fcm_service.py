"""Firebase Cloud Messaging (FCM) push for the native NettoDesk app.

Counterpart to the web-push service (app/services/push_service.py, VAPID
for browsers): this one reaches the Android/iOS app through the FCM
HTTP v1 API.

Configuration comes only from the environment, never from the repo:
  FCM_PROJECT_ID            Firebase project id, e.g. "nettodesk-12345"
  FCM_SERVICE_ACCOUNT_JSON  the service-account key JSON (one line), or
  FCM_SERVICE_ACCOUNT_FILE  path to that JSON file on the server

Without them the service is safely disabled: every notify call returns 0
and logs one line, exactly like billing/Sentry when unconfigured.
Sending never raises into the caller — a broken push service must not
break order sync, chat or printing. Tokens FCM reports as UNREGISTERED
(app uninstalled / token rotated away) are deleted.

Notification texts carry no customer data (same rule as web push); the
data payload only tells the app which section to open on tap:
  new order -> orders, buyer message -> messages, print failed -> alerts.
"""

import base64
import json
import logging
import os
import time
from datetime import datetime, timezone

import httpx
from sqlalchemy.orm import Session

from app.models.push_device import PushDeviceToken

log = logging.getLogger("fcm")

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"

# tag (as used by push_service.notify_tenant) -> (data type, app section)
_TAG_ROUTES = {
    "new-order": ("new_order", "orders"),
    "buyer-message": ("buyer_message", "messages"),
    "print-failed": ("print_failed", "alerts"),
    "test": ("test", "alerts"),
}

_access_token_cache: dict = {"token": None, "expires_at": 0.0}


def _service_account() -> dict | None:
    raw = os.environ.get("FCM_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw:
        path = os.environ.get("FCM_SERVICE_ACCOUNT_FILE", "").strip()
        if path:
            try:
                with open(path, encoding="utf-8") as fh:
                    raw = fh.read()
            except OSError as exc:
                log.warning("FCM service account file unreadable: %s", exc)
                return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        log.warning("FCM_SERVICE_ACCOUNT_JSON is not valid JSON; FCM disabled")
        return None
    if not data.get("client_email") or not data.get("private_key"):
        log.warning("FCM service account JSON incomplete; FCM disabled")
        return None
    return data


def project_id() -> str:
    configured = os.environ.get("FCM_PROJECT_ID", "").strip()
    if configured:
        return configured
    account = _service_account()
    return (account or {}).get("project_id", "") or ""


def is_configured() -> bool:
    return bool(project_id() and _service_account())


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _signed_jwt(account: dict, now: int) -> str:
    """RS256 JWT for the OAuth2 service-account flow (no extra deps:
    `cryptography` is already a backend requirement)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    header = {"alg": "RS256", "typ": "JWT"}
    claims = {
        "iss": account["client_email"],
        "scope": FCM_SCOPE,
        "aud": TOKEN_URL,
        "iat": now,
        "exp": now + 3600,
    }
    signing_input = ".".join(
        _b64url(json.dumps(part, separators=(",", ":")).encode())
        for part in (header, claims)
    )
    key = serialization.load_pem_private_key(
        account["private_key"].encode(), password=None)
    signature = key.sign(
        signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64url(signature)}"


def _access_token(client: httpx.Client) -> str | None:
    now = time.time()
    if _access_token_cache["token"] and _access_token_cache["expires_at"] > now + 60:
        return _access_token_cache["token"]
    account = _service_account()
    if account is None:
        return None
    response = client.post(TOKEN_URL, data={
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": _signed_jwt(account, int(now)),
    })
    if response.status_code != 200:
        log.warning("FCM OAuth token request failed: %s", response.status_code)
        return None
    body = response.json()
    _access_token_cache["token"] = body["access_token"]
    _access_token_cache["expires_at"] = now + int(body.get("expires_in", 3600))
    return _access_token_cache["token"]


# --- device token registry ---------------------------------------------------


def register_token(db: Session, user, token: str, platform: str,
                   app_version: str | None,
                   token_kind: str = "fid") -> PushDeviceToken:
    # Read the ids first: touching an expired `user` after db.add() would
    # autoflush the half-filled row.
    tenant_id, user_id = user.tenant_id, user.id
    row = db.query(PushDeviceToken).filter(PushDeviceToken.token == token).first()
    if row is None:
        row = PushDeviceToken(token=token, tenant_id=tenant_id,
                              user_id=user_id, platform=platform)
        db.add(row)
    # A device belongs to whoever signed in on it last (shared device).
    row.tenant_id, row.user_id = tenant_id, user_id
    row.platform = platform
    row.token_kind = token_kind if token_kind in ("fid", "token") else "fid"
    row.app_version = (app_version or "")[:20] or None
    row.last_seen_at = datetime.now(timezone.utc)
    db.commit()
    return row


def unregister_token(db: Session, user, token: str) -> bool:
    row = (db.query(PushDeviceToken)
           .filter(PushDeviceToken.token == token,
                   PushDeviceToken.user_id == user.id).first())
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True


# --- sending -----------------------------------------------------------------


def _message(token: str, title: str, body: str, url: str, tag: str,
             token_kind: str = "fid") -> dict:
    msg_type, section = _TAG_ROUTES.get(tag, (tag or "alert", "alerts"))
    target = "fid" if token_kind == "fid" else "token"
    return {
        "message": {
            target: token,
            "notification": {"title": title, "body": body},
            "data": {"type": msg_type, "section": section,
                     "url": url or "", "tag": tag or ""},
            "android": {
                "priority": "high",
                "notification": {"channel_id": "nettodesk_default"},
            },
            "apns": {"payload": {"aps": {"sound": "default"}}},
        }
    }


def _is_unregistered(response: httpx.Response) -> bool:
    if response.status_code == 404:
        return True
    try:
        details = response.json().get("error", {}).get("details", [])
    except ValueError:
        return False
    return any(d.get("errorCode") == "UNREGISTERED" for d in details)


def notify_tenant(db: Session, tenant_id, title: str, body: str, url: str,
                  tag: str, *, client: httpx.Client | None = None) -> int:
    """Sends to every app device of the tenant; returns how many accepted
    it. Same signature as push_service.notify_tenant so the existing
    call sites (new order / buyer message / print failed / test) can fan
    out to both channels. Disabled-safe and never raises."""
    try:
        if not is_configured():
            return 0
        rows = (db.query(PushDeviceToken)
                .filter(PushDeviceToken.tenant_id == tenant_id).all())
        if not rows:
            return 0
        own_client = client is None
        client = client or httpx.Client(timeout=15)
        try:
            access = _access_token(client)
            if not access:
                return 0
            sent = 0
            for row in rows:
                try:
                    response = client.post(
                        SEND_URL.format(project=project_id()),
                        headers={"Authorization": f"Bearer {access}"},
                        json=_message(row.token, title, body, url, tag,
                                      getattr(row, "token_kind", "fid")),
                    )
                except Exception as exc:  # noqa: BLE001 - push never breaks callers
                    log.warning("FCM send to device %s failed: %s", row.id, exc)
                    continue
                if _is_unregistered(response):
                    db.delete(row)
                elif 200 <= response.status_code < 300:
                    sent += 1
                    row.last_seen_at = datetime.now(timezone.utc)
                else:
                    log.warning("FCM answered %s for device %s",
                                response.status_code, row.id)
            db.commit()
            return sent
        finally:
            if own_client:
                client.close()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        log.warning("FCM notification failed: %s", exc)
        return 0


def notify_new_orders(db: Session, tenant_id, count: int) -> int:
    if count <= 0:
        return 0
    body = ("Eine neue Bestellung ist eingegangen." if count == 1
            else f"{count} neue Bestellungen sind eingegangen.")
    return notify_tenant(db, tenant_id, "NettoDesk: Neue Bestellung", body,
                         "/app/orders.html", "new-order")


def notify_buyer_message(db: Session, tenant_id, count: int = 1) -> int:
    body = ("Eine neue Kundennachricht wartet auf eine Antwort." if count == 1
            else f"{count} neue Kundennachrichten warten auf eine Antwort.")
    return notify_tenant(db, tenant_id, "NettoDesk: Neue Kundennachricht",
                         body, "/app/ebay-tools.html", "buyer-message")


def notify_print_failed(db: Session, tenant_id) -> int:
    return notify_tenant(
        db, tenant_id, "NettoDesk: Druck fehlgeschlagen",
        "Ein Versandetikett konnte nicht gedruckt werden. Bitte Drucker prüfen.",
        "/app/print-agents.html", "print-failed")
