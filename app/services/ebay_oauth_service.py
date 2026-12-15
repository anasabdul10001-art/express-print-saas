"""
eBay OAuth 2.0 (Authorization Code flow) for connecting a tenant's eBay
seller account.

Flow implemented here:
    1. build_authorize_url()  -> tenant clicks "Connect eBay", browser goes
                                   to eBay's consent screen
    2. eBay redirects back to our /ebay/callback with ?code=...&state=...
    3. handle_callback()      -> validates state (CSRF), exchanges the code
                                   for access + refresh tokens, stores them
                                   encrypted
    4. get_valid_access_token() -> called by the order-sync service whenever
                                     it needs to call eBay's API; transparently
                                     refreshes the token if it's expired
"""

import base64
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from uuid import UUID

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy.orm import Session

from app.config import settings
from app.core.crypto import decrypt_token, encrypt_token
from app.models.ebay_account import EbayAccount, EbayOAuthState

EBAY_URLS = {
    "SANDBOX": {
        "authorize": "https://auth.sandbox.ebay.com/oauth2/authorize",
        "token": "https://api.sandbox.ebay.com/identity/v1/oauth2/token",
    },
    "PRODUCTION": {
        "authorize": "https://auth.ebay.com/oauth2/authorize",
        "token": "https://api.ebay.com/identity/v1/oauth2/token",
    },
}

# Keep this list to exactly what the platform actually uses today.
# Adding scopes later just means re-running the consent flow, it's not a
# breaking change - so there's no reason to over-ask up front.
CORE_SCOPES = " ".join(
    [
        "https://api.ebay.com/oauth/api_scope/sell.fulfillment",
        "https://api.ebay.com/oauth/api_scope/sell.inventory",
        # Lets us show which eBay account is connected next to "Connected".
        "https://api.ebay.com/oauth/api_scope/commerce.identity.readonly",
        # Real eBay fees per sale, so the profit shown is net of fees.
        "https://api.ebay.com/oauth/api_scope/sell.finances",
    ]
)
# Core + the optional extras (messages, analytics, policies, disputes, push).
SCOPES = " ".join([CORE_SCOPES, settings.ebay_extra_scopes]).strip()

# Accounts connected before the identity scope existed hold refresh tokens
# that eBay rejects with invalid_scope when asked for SCOPES above. Refreshing
# with this narrower list keeps them working until they reconnect.
LEGACY_SCOPES = " ".join(
    [
        "https://api.ebay.com/oauth/api_scope/sell.fulfillment",
        "https://api.ebay.com/oauth/api_scope/sell.inventory",
    ]
)

IDENTITY_USER_URLS = {
    "SANDBOX": "https://apiz.sandbox.ebay.com/commerce/identity/v1/user/",
    "PRODUCTION": "https://apiz.ebay.com/commerce/identity/v1/user/",
}

STATE_TTL_MINUTES = 10


def build_authorize_url(tenant_id: UUID, db: Session) -> str:
    state = secrets.token_urlsafe(32)
    db.add(
        EbayOAuthState(
            tenant_id=tenant_id,
            state=state,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=STATE_TTL_MINUTES),
        )
    )
    db.commit()

    params = {
        "client_id": settings.ebay_client_id,
        "redirect_uri": settings.ebay_ru_name,  # eBay's "RuName", not a raw URL
        "response_type": "code",
        "state": state,
        "scope": SCOPES,
        # Always show eBay's sign-in, so a second account can be chosen
        # instead of silently re-using the browser's current eBay session.
        "prompt": "login",
    }
    base_url = EBAY_URLS[settings.ebay_environment]["authorize"]
    return f"{base_url}?{urlencode(params)}"


def handle_callback(code: str, state: str, db: Session) -> EbayAccount:
    oauth_state = db.query(EbayOAuthState).filter(EbayOAuthState.state == state).first()
    if not oauth_state:
        raise ValueError("invalid_or_unknown_state")

    tenant_id = oauth_state.tenant_id
    is_expired = oauth_state.expires_at < datetime.now(timezone.utc)

    # One-time use regardless of outcome - a state must never be replayable.
    db.delete(oauth_state)
    db.commit()

    if is_expired:
        raise ValueError("authorization_request_expired")

    payload = _exchange_code_for_tokens(code)
    username, immutable_id = _fetch_identity(payload["access_token"], settings.ebay_environment)
    account = _store_tokens(tenant_id, payload, db, username, immutable_id)

    account.ebay_user_id, account.ebay_immutable_id = username, immutable_id
    db.commit()
    db.refresh(account)
    return account


def get_valid_access_token(account: EbayAccount, db: Session) -> str:
    """Returns a usable access token, refreshing first if needed. Called by
    whatever service talks to eBay's Order/Inventory APIs."""
    now = datetime.now(timezone.utc)
    buffer = timedelta(minutes=2)  # refresh a bit early, never on the exact edge

    if account.access_token_expires_at and account.access_token_expires_at > now + buffer:
        return _decrypt(account, db, account.access_token_encrypted)

    return _refresh_access_token(account, db)


def _decrypt(account: EbayAccount, db: Session, value: str) -> str:
    """A stored token that was encrypted with another TOKEN_ENCRYPTION_KEY never
    becomes readable again: the account needs to be connected anew. Marking it
    ERROR stops every loop from retrying it, and the error says why (Fernet's
    own InvalidToken has no message at all).

    Only when the current key reads another account, though. If it reads none,
    the key itself may be wrong, and marking would disconnect every shop for
    good, even after the right key is back."""
    try:
        return decrypt_token(value)
    except InvalidToken:
        if not _key_reads_another_account(account, db):
            raise ValueError("ebay_token_unreadable_check_encryption_key") from None
        account.status = "ERROR"
        db.commit()
        raise ValueError("ebay_token_unreadable_reconnect_required") from None


def _key_reads_another_account(account: EbayAccount, db: Session) -> bool:
    others = db.query(EbayAccount.refresh_token_encrypted).filter(
        EbayAccount.id != account.id, EbayAccount.status == "CONNECTED",
        EbayAccount.refresh_token_encrypted.isnot(None))
    for (value,) in others:
        try:
            decrypt_token(value)
            return True
        except InvalidToken:
            continue
    return False


def disconnect(account: EbayAccount, db: Session) -> None:
    account.access_token_encrypted = None
    account.refresh_token_encrypted = None
    account.access_token_expires_at = None
    account.refresh_token_expires_at = None
    account.status = "DISCONNECTED"
    db.commit()


# ---------------------------------------------------------------------------
# internals
# ---------------------------------------------------------------------------

def _basic_auth_header() -> dict:
    raw = f"{settings.ebay_client_id}:{settings.ebay_client_secret}".encode()
    return {"Authorization": f"Basic {base64.b64encode(raw).decode()}"}


def _exchange_code_for_tokens(code: str) -> dict:
    token_url = EBAY_URLS[settings.ebay_environment]["token"]
    resp = httpx.post(
        token_url,
        headers={**_basic_auth_header(), "Content-Type": "application/x-www-form-urlencoded"},
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.ebay_ru_name,
        },
        timeout=15.0,
    )
    if resp.status_code != 200:
        # Never leak client_secret; eBay's error body doesn't contain it, but
        # be deliberate about only surfacing the response body.
        raise ValueError(f"ebay_token_exchange_failed: {resp.text}")
    return resp.json()


def _fetch_identity(access_token: str, environment: str) -> tuple[str | None, str | None]:
    """
    The connected account's (username, permanent user id), or Nones if eBay
    won't say. Showing the name is informational and the deletion flow can
    still match on what sync fills in, so a failure must never fail the
    connection itself.
    """
    try:
        resp = httpx.get(
            IDENTITY_USER_URLS[environment],
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10.0,
        )
        if resp.status_code != 200:
            return None, None
        body = resp.json()
        return body.get("username"), body.get("userId")
    except (httpx.HTTPError, ValueError):
        return None, None


def _find_account_for_identity(
    tenant_id: UUID, username: str | None, immutable_id: str | None, db: Session
) -> EbayAccount | None:
    """
    The tenant's existing row for this eBay account, so reconnecting the same
    account refreshes it instead of adding a duplicate, while a different
    account gets its own row. A row from before identities were stored
    (no username/id) is adopted when it is the tenant's only such row.
    """
    rows = db.query(EbayAccount).filter(EbayAccount.tenant_id == tenant_id).all()
    for row in rows:
        if immutable_id and row.ebay_immutable_id == immutable_id:
            return row
        if username and row.ebay_user_id == username:
            return row
    unnamed = [r for r in rows if not r.ebay_user_id and not r.ebay_immutable_id]
    if (username or immutable_id) and len(unnamed) == 1 and len(rows) == 1:
        return unnamed[0]
    if not (username or immutable_id) and len(rows) == 1:
        return rows[0]  # eBay would not tell who this is; keep the single-account behaviour
    return None


def _store_tokens(
    tenant_id: UUID, payload: dict, db: Session, username: str | None = None, immutable_id: str | None = None
) -> EbayAccount:
    account = _find_account_for_identity(tenant_id, username, immutable_id, db)
    if not account:
        account = EbayAccount(tenant_id=tenant_id)
        db.add(account)

    now = datetime.now(timezone.utc)
    account.access_token_encrypted = encrypt_token(payload["access_token"])
    account.access_token_expires_at = now + timedelta(seconds=payload["expires_in"])

    if "refresh_token" in payload:
        account.refresh_token_encrypted = encrypt_token(payload["refresh_token"])
        # eBay typically issues an 18-month refresh token; fall back safely
        # if the field is ever missing from the response.
        refresh_ttl = payload.get("refresh_token_expires_in", 47_304_000)
        account.refresh_token_expires_at = now + timedelta(seconds=refresh_ttl)

    account.status = "CONNECTED"
    account.environment = settings.ebay_environment
    account.connected_at = account.connected_at or now
    db.commit()
    db.refresh(account)
    return account


def _refresh_access_token(account: EbayAccount, db: Session) -> str:
    if not account.refresh_token_encrypted:
        account.status = "ERROR"
        db.commit()
        raise ValueError("no_refresh_token_reconnect_required")

    refresh_token = _decrypt(account, db, account.refresh_token_encrypted)
    token_url = EBAY_URLS[account.environment]["token"]

    def request_refresh(scopes: str) -> httpx.Response:
        return httpx.post(
            token_url,
            headers={**_basic_auth_header(), "Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "scope": scopes,
            },
            timeout=15.0,
        )

    # Newest scope set first; older connections only hold fewer scopes and
    # eBay answers invalid_scope for anything they were not granted.
    resp = request_refresh(SCOPES)
    for fallback in (CORE_SCOPES, LEGACY_SCOPES):
        if resp.status_code != 200 and "invalid_scope" in resp.text:
            resp = request_refresh(fallback)
    if resp.status_code != 200:
        account.status = "ERROR"
        db.commit()
        raise ValueError(f"ebay_token_refresh_failed: {resp.text}")

    payload = resp.json()
    now = datetime.now(timezone.utc)
    account.access_token_encrypted = encrypt_token(payload["access_token"])
    account.access_token_expires_at = now + timedelta(seconds=payload["expires_in"])
    account.status = "CONNECTED"
    db.commit()
    return payload["access_token"]
