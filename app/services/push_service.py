"""Web-push notifications for the installable NettoDesk app (PWA).

Events (German text, no customer data in the notification itself):
  - new order imported (eBay/Shopify/Amazon sync) -> /app/orders.html
  - new eBay buyer message (background watcher, only for tenants with a
    subscription) -> /app/ebay-tools.html
  - print job failed -> /app/print-agents.html

Sending never raises into the caller: a broken push service must not break
order sync or printing. Dead subscriptions (404/410 from the push service)
are deleted.
"""

import base64
import json
import logging
import time
from datetime import datetime, timedelta, timezone

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy.orm import Session

from app.config import settings
from app.models.ebay_account import EbayAccount
from app.models.push import PushSeenMessage, PushSubscription, PushVapidKeys

log = logging.getLogger("push")

MESSAGE_LOOK_BACK_DAYS = 3
WATCH_EVERY_SECONDS = 15 * 60  # buyer-message watch pacing; the loop ticks every 5 minutes
_last_watch: dict[str, float] = {}


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _generate_keys() -> tuple[str, str]:
    """(public key base64url raw point, private key PEM)."""
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    return _b64url(public), private_pem


def vapid_keys(db: Session) -> tuple[str, str]:
    """(public, private PEM). Environment wins; otherwise one generated pair
    is kept in the database (private key Fernet-encrypted), so subscriptions
    survive restarts and deploys without any secret in the repository."""
    if settings.vapid_public_key and settings.vapid_private_key:
        return settings.vapid_public_key, settings.vapid_private_key
    row = db.query(PushVapidKeys).first()
    if row is None:
        from app.core.crypto import encrypt_token
        public, private_pem = _generate_keys()
        row = PushVapidKeys(public_key=public,
                            private_key_encrypted=encrypt_token(private_pem))
        db.add(row)
        db.commit()
        return public, private_pem
    from app.core.crypto import decrypt_token
    return row.public_key, decrypt_token(row.private_key_encrypted)


def public_key(db: Session) -> str:
    return vapid_keys(db)[0]


def subscribe(db: Session, user, endpoint: str, p256dh: str, auth: str,
              user_agent: str | None) -> PushSubscription:
    row = db.query(PushSubscription).filter(PushSubscription.endpoint == endpoint).first()
    if row is None:
        row = PushSubscription(endpoint=endpoint)
        db.add(row)
    # An endpoint belongs to whoever enabled it last (shared device).
    row.tenant_id, row.user_id = user.tenant_id, user.id
    row.p256dh, row.auth = p256dh, auth
    row.user_agent = (user_agent or "")[:500] or None
    row.last_seen_at = datetime.now(timezone.utc)
    db.commit()
    return row


def unsubscribe(db: Session, user, endpoint: str) -> bool:
    row = (db.query(PushSubscription)
           .filter(PushSubscription.endpoint == endpoint,
                   PushSubscription.user_id == user.id).first())
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True


def _send(subscription: PushSubscription, payload: str, private_pem: str) -> int:
    """One notification; returns the push service's HTTP status. Split out so
    tests can replace it instead of talking to a real push service."""
    from pywebpush import WebPushException, webpush
    try:
        response = webpush(
            subscription_info={
                "endpoint": subscription.endpoint,
                "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
            },
            data=payload,
            vapid_private_key=private_pem,
            vapid_claims={"sub": settings.vapid_subject},
            ttl=3600,
        )
        return response.status_code
    except WebPushException as exc:
        return exc.response.status_code if exc.response is not None else 0


def notify_tenant(db: Session, tenant_id, title: str, body: str, url: str,
                  tag: str) -> int:
    """Sends to every device of the tenant; returns how many accepted it.

    Fans out to both channels: web push (below) and the native app via
    FCM (app/services/fcm_service.py, safely disabled until its env is
    set). FCM runs first so a tenant with only the app - no web-push
    subscription - is still notified.
    """
    from app.services import fcm_service
    fcm_sent = fcm_service.notify_tenant(db, tenant_id, title, body, url, tag)
    try:
        rows = (db.query(PushSubscription)
                .filter(PushSubscription.tenant_id == tenant_id).all())
        if not rows:
            return fcm_sent
        _, private_pem = vapid_keys(db)
        payload = json.dumps({"title": title, "body": body, "url": url, "tag": tag})
        sent = 0
        for row in rows:
            try:
                status = _send(row, payload, private_pem)
            except Exception as exc:  # noqa: BLE001 - push must never break the caller
                log.warning("push to subscription %s failed: %s", row.id, exc)
                continue
            if status in (404, 410):
                db.delete(row)
            elif 200 <= status < 300:
                sent += 1
                row.last_seen_at = datetime.now(timezone.utc)
            else:
                log.warning("push service answered %s for subscription %s", status, row.id)
        db.commit()
        return sent + fcm_sent
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        log.warning("push notification failed: %s", exc)
        return fcm_sent


def notify_new_orders(db: Session, tenant_id, count: int) -> None:
    if count <= 0:
        return
    body = ("Eine neue Bestellung ist eingegangen." if count == 1
            else f"{count} neue Bestellungen sind eingegangen.")
    notify_tenant(db, tenant_id, "NettoDesk: Neue Bestellung", body,
                  "/app/orders.html", "new-order")


def notify_print_failed(db: Session, tenant_id) -> None:
    notify_tenant(db, tenant_id, "NettoDesk: Druck fehlgeschlagen",
                  "Ein Versandetikett konnte nicht gedruckt werden. Bitte Drucker prüfen.",
                  "/app/print-agents.html", "print-failed")


def watch_buyer_messages(db: Session, now: datetime | None = None) -> int:
    """Background job: new eBay buyer messages -> push. Only tenants with a
    web-push subscription or a native-app device are read at all; the first
    watch of an account only seeds the seen table, so old messages never
    notify."""
    from app.models.push_device import PushDeviceToken
    from app.services import auto_ack_service, ebay_oauth_service

    now = now or datetime.now(timezone.utc)
    tenant_ids = list({tid for (tid,) in db.query(PushSubscription.tenant_id).distinct()}
                      | {tid for (tid,) in db.query(PushDeviceToken.tenant_id).distinct()})
    if not tenant_ids:
        return 0
    notified = 0
    accounts = (db.query(EbayAccount)
                .filter(EbayAccount.tenant_id.in_(tenant_ids),
                        EbayAccount.status == "CONNECTED").all())
    for account in accounts:
        if time.time() - _last_watch.get(str(account.id), 0) < WATCH_EVERY_SECONDS:
            continue
        _last_watch[str(account.id)] = time.time()
        try:
            token = ebay_oauth_service.get_valid_access_token(account, db)
            heads = auto_ack_service._new_headers(
                account, token, now - timedelta(days=MESSAGE_LOOK_BACK_DAYS), now)
        except Exception as exc:  # noqa: BLE001 - next tick tries again
            db.rollback()
            log.warning("push message watch failed for account %s: %s", account.id, exc)
            continue
        own = (account.ebay_user_id or "").lower()
        member = [h for h in heads if h["sender"].lower() not in ("ebay", own, "")]
        seen = {mid for (mid,) in db.query(PushSeenMessage.message_id)
                .filter(PushSeenMessage.ebay_account_id == account.id)}
        fresh = [h for h in member if h["id"] not in seen]
        for h in fresh:
            db.add(PushSeenMessage(tenant_id=account.tenant_id,
                                   ebay_account_id=account.id, message_id=h["id"]))
        db.commit()
        if fresh and seen:  # seen empty = first watch: seed only
            body = ("Eine neue Kundennachricht wartet auf eine Antwort." if len(fresh) == 1
                    else f"{len(fresh)} neue Kundennachrichten warten auf eine Antwort.")
            notified += notify_tenant(db, account.tenant_id,
                                      "NettoDesk: Neue Kundennachricht", body,
                                      "/app/ebay-tools.html", "buyer-message")
    return notified
