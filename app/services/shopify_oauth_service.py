"""
Shopify OAuth 2.0 (authorization-code grant) for connecting a tenant's store.

    1. build_authorize_url(shop)  -> merchant is sent to their store's consent screen
    2. Shopify redirects to /shopify/callback?code&hmac&shop&state&timestamp
    3. handle_callback()          -> checks the HMAC (Shopify signs every redirect with
                                     the app secret) and the CSRF state, exchanges the
                                     code for an offline access token, stores it encrypted
    4. get_access_token()         -> renews the token when it is about to run out
Shopify requires expiring tokens for every app created since 01.12.2026: the access
token lasts one hour, its refresh token 90 days, and each renewal brings a new pair.
Two renewals of one store at the same time can leave one of them with a replaced token,
so they run one after the other. A refused refresh token is final: the account is marked
ERROR (the seller sees "bitte neu verbinden") and has to be connected again.
"""

import hashlib
import hmac
import re
import secrets
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from uuid import UUID

import httpx
from sqlalchemy.orm import Session, object_session

from app.config import settings
from app.core.crypto import decrypt_token, encrypt_token
from app.models.shopify_account import ShopifyAccount, ShopifyOAuthState

STATE_TTL_MINUTES = 10
RENEW_BEFORE = timedelta(minutes=5)
_locks: dict[tuple, threading.Lock] = defaultdict(threading.Lock)  # one renewal per store at a time
_DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9\-]*\.myshopify\.com$")


def normalize_shop(raw: str) -> str:
    """'My-Store', 'my-store.myshopify.com' or 'https://my-store.myshopify.com/admin'
    -> 'my-store.myshopify.com'. Anything that is not a myshopify.com host is
    rejected: the domain is used to build URLs the token is sent to, so it must
    never be attacker-chosen."""
    shop = (raw or "").strip().lower()
    shop = re.sub(r"^https?://", "", shop).split("/")[0]
    if shop and "." not in shop:
        shop += ".myshopify.com"
    if not _DOMAIN_RE.match(shop):
        raise ValueError("invalid_shop_domain")
    return shop


def configured() -> bool:
    return bool(settings.shopify_client_id and settings.shopify_client_secret)


def build_authorize_url(tenant_id: UUID, shop_input: str, db: Session) -> str:
    if not configured():
        raise ValueError("shopify_not_configured")
    shop = normalize_shop(shop_input)
    state = secrets.token_urlsafe(32)
    db.add(ShopifyOAuthState(
        tenant_id=tenant_id,
        shop_domain=shop,
        state=state,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=STATE_TTL_MINUTES),
    ))
    db.commit()
    params = {
        "client_id": settings.shopify_client_id,
        "scope": settings.shopify_scopes,
        "redirect_uri": settings.shopify_redirect_uri,
        "state": state,
    }
    return f"https://{shop}/admin/oauth/authorize?{urlencode(params)}"


def verify_hmac(query: dict) -> bool:
    """Shopify's signature: HMAC-SHA256 (app secret) over the sorted key=value
    pairs of the query string without the hmac parameter itself."""
    given = query.get("hmac")
    if not given or not settings.shopify_client_secret:
        return False
    message = "&".join(f"{k}={v}" for k, v in sorted(query.items()) if k != "hmac")
    expected = hmac.new(settings.shopify_client_secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, given)


def handle_callback(query: dict, db: Session) -> ShopifyAccount:
    if not verify_hmac(query):
        raise ValueError("invalid_hmac")
    code, state = query.get("code"), query.get("state")
    if not code or not state:
        raise ValueError("missing_params")

    oauth_state = db.query(ShopifyOAuthState).filter(ShopifyOAuthState.state == state).first()
    if not oauth_state:
        raise ValueError("invalid_or_unknown_state")
    tenant_id, expected_shop = oauth_state.tenant_id, oauth_state.shop_domain
    expired = oauth_state.expires_at < datetime.now(timezone.utc)
    db.delete(oauth_state)  # one-time use, whatever happens next
    db.commit()
    if expired:
        raise ValueError("authorization_request_expired")

    shop = normalize_shop(query.get("shop", ""))
    if shop != expected_shop:
        raise ValueError("shop_mismatch")

    with _locks[(str(tenant_id), shop)]:
        return _connect(tenant_id, shop, code, db)


def _token_request(shop: str, **params) -> httpx.Response:
    return httpx.post(
        f"https://{shop}/admin/oauth/access_token",
        data={"client_id": settings.shopify_client_id, "client_secret": settings.shopify_client_secret, **params},
        headers={"Accept": "application/json"}, timeout=15.0)


def _store_tokens(account: ShopifyAccount, payload: dict) -> None:
    now = datetime.now(timezone.utc)

    def until(key):
        return now + timedelta(seconds=int(payload[key])) if payload.get(key) else None

    refresh = payload.get("refresh_token")
    account.access_token_encrypted = encrypt_token(payload["access_token"])
    account.access_token_expires_at = until("expires_in")
    account.refresh_token_encrypted = encrypt_token(refresh) if refresh else None
    account.refresh_token_expires_at = until("refresh_token_expires_in")
    account.scopes = payload.get("scope") or account.scopes


def _connect(tenant_id: UUID, shop: str, code: str, db: Session) -> ShopifyAccount:
    resp = _token_request(shop, code=code, expiring="1")
    if resp.status_code != 200:
        raise ValueError(f"shopify_token_exchange_failed: {resp.text[:300]}")
    payload = resp.json()
    if not payload.get("access_token"):
        raise ValueError("shopify_token_exchange_failed: no access_token")

    account = (
        db.query(ShopifyAccount)
        .filter(ShopifyAccount.tenant_id == tenant_id, ShopifyAccount.shop_domain == shop)
        .first()
    )
    if not account:
        account = ShopifyAccount(tenant_id=tenant_id, shop_domain=shop)
        db.add(account)
    _store_tokens(account, payload)
    account.status = "CONNECTED"
    account.connected_at = account.connected_at or datetime.now(timezone.utc)
    db.commit()
    db.refresh(account)
    return account


def get_access_token(account: ShopifyAccount) -> str:
    if not account.access_token_encrypted:
        raise ValueError("no_token_reconnect_required")
    if _runs_out(account):
        _renew(account)
    return decrypt_token(account.access_token_encrypted)


def _runs_out(account: ShopifyAccount) -> bool:
    expires = account.access_token_expires_at
    return expires is not None and expires - datetime.now(timezone.utc) < RENEW_BEFORE


def _renew(account: ShopifyAccount) -> None:
    db = object_session(account)
    db.commit()  # no row of ours may stay locked while waiting for another renewal of this store
    with _locks[(str(account.tenant_id), account.shop_domain)]:
        db.refresh(account)
        if not account.access_token_encrypted:
            raise ValueError("no_token_reconnect_required")
        if not _runs_out(account):
            return  # somebody else has just done it
        if not account.refresh_token_encrypted:
            connection_lost(account)
            raise ValueError("no_refresh_token_reconnect_required")
        resp = _token_request(account.shop_domain, grant_type="refresh_token",
                              refresh_token=decrypt_token(account.refresh_token_encrypted))
        if resp.status_code == 401:  # expired, replaced or app uninstalled: Shopify says not to try again
            connection_lost(account)
            raise ValueError("shopify_unauthorized (401): reconnect the store")
        if resp.status_code != 200 or not resp.json().get("access_token"):
            # Shopify is busy or down: the refresh token we hold stays good for the next try.
            raise ValueError(f"shopify_token_renewal_failed ({resp.status_code}): please try again later")
        _store_tokens(account, resp.json())
        db.commit()


def connection_lost(account: ShopifyAccount) -> None:
    """The seller has to connect the store again; the bell and the morning e-mail say so."""
    db = object_session(account)
    if db is None:
        return
    db.rollback()  # whatever was under way failed with this answer
    account.status = "ERROR"
    account.access_token_encrypted = account.refresh_token_encrypted = None
    account.access_token_expires_at = account.refresh_token_expires_at = None
    db.commit()


def disconnect(account: ShopifyAccount, db: Session) -> None:
    account.access_token_encrypted = account.refresh_token_encrypted = None
    account.access_token_expires_at = account.refresh_token_expires_at = None
    account.status = "DISCONNECTED"
    db.commit()
