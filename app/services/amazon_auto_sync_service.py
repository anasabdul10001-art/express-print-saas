"""Automatic Amazon order sync, as a background_jobs tick.

auto_sync.py / live_sync.py are eBay-only, so Amazon orders used to arrive
only when someone pressed POST /amazon/sync-orders. Amazon's searchOrders
is heavily rate limited (~1 request / 3 minutes sustained, noted in
amazon_service.py), so per-account syncs are spaced >= MIN_INTERVAL_MINUTES
(measured from the account's stored last_sync_at) and a 429 backs the
account off instead of retrying in a hot loop. ERROR accounts (refresh
token revoked) are never synced -- the seller must reconnect first.

The 429 backoff is kept in memory: last_sync_at in the database already
enforces the spacing across restarts, and a restart losing a backoff can
at worst cause one early attempt that 429s again and re-arms the backoff.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

log = logging.getLogger("amazon_auto_sync")

MIN_INTERVAL_MINUTES = 15
RATE_LIMIT_BACKOFF_MINUTES = 30

# account_id (str) -> do not sync before this moment (429 backoff)
_backoff_until: dict[str, datetime] = {}


@dataclass
class AccountState:
    account_id: str
    tenant_id: str
    status: str = "CONNECTED"  # CONNECTED / DISCONNECTED / ERROR
    last_sync_at: datetime | None = None
    backoff_until: datetime | None = None


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _is_rate_limited(text: str) -> bool:
    return "429" in text or "RateLimited" in text or "Anfragelimit" in text


def due_accounts(accounts, now=None, interval_minutes=MIN_INTERVAL_MINUTES):
    now = now or datetime.now(timezone.utc)
    interval = timedelta(minutes=max(interval_minutes, MIN_INTERVAL_MINUTES))
    due = []
    for a in accounts:
        if a.status != "CONNECTED":
            continue  # ERROR = token revoked; seller must reconnect, never hammer
        if _aware(a.backoff_until) and _aware(a.backoff_until) > now:
            continue
        last = _aware(a.last_sync_at)
        if last and now - last < interval:
            continue
        due.append(a)
    return due


def run_due_accounts(accounts, sync_one, now=None):
    """sync_one(account) -> dict like amazon_service.sync_orders. It may
    raise on quota errors, or -- as amazon_service.sync_orders does --
    report the 429 in its "notes" instead of raising; both back off.
    One broken account never stops the others; results are per account."""
    now = now or datetime.now(timezone.utc)
    results = []
    for a in due_accounts(accounts, now):
        try:
            outcome = sync_one(a)
        except Exception as exc:  # noqa: BLE001 - isolate per account
            text = str(exc)
            if _is_rate_limited(text) or _is_rate_limited(type(exc).__name__):
                a.backoff_until = now + timedelta(minutes=RATE_LIMIT_BACKOFF_MINUTES)
                results.append({"account_id": a.account_id, "ok": False,
                                "rate_limited": True})
            else:
                results.append({"account_id": a.account_id, "ok": False,
                                "error": text[:200]})
            continue
        notes = outcome.get("notes") if isinstance(outcome, dict) else None
        if notes and any(_is_rate_limited(str(n)) for n in notes):
            # amazon_service.sync_orders caught the 429 itself and did not
            # stamp last_sync_at; without this backoff the next 5-minute
            # background tick would ask Amazon again right away.
            a.backoff_until = now + timedelta(minutes=RATE_LIMIT_BACKOFF_MINUTES)
            results.append({"account_id": a.account_id, "ok": False,
                            "rate_limited": True, "result": outcome})
            continue
        a.last_sync_at = now
        a.backoff_until = None
        results.append({"account_id": a.account_id, "ok": True, "result": outcome})
    return results


def run_due(db) -> list[dict]:
    """Background tick (background_jobs.py, every 5 minutes; the spacing
    above decides who is actually due). No-op while Amazon is not
    configured -- no production values, no sync attempts."""
    from app.models.amazon_account import AmazonAccount
    from app.services import (amazon_oauth_service, amazon_service,
                              channel_stock_service, live_sync)

    if not amazon_oauth_service.configured():
        return []
    rows = (db.query(AmazonAccount)
            .filter(AmazonAccount.status == "CONNECTED")
            .order_by(AmazonAccount.connected_at).all())
    states = {str(row.id): AccountState(
        account_id=str(row.id), tenant_id=str(row.tenant_id), status=row.status,
        last_sync_at=row.last_sync_at,
        backoff_until=_backoff_until.get(str(row.id))) for row in rows}
    by_id = {str(row.id): row for row in rows}

    def sync_one(state: AccountState) -> dict:
        account = by_id[state.account_id]
        # Same tenant lock as POST /amazon/sync-orders: two imports at
        # once would book an order twice.
        try:
            with live_sync.lock_for(account.tenant_id):
                outcome = amazon_service.sync_orders(account, account.tenant_id, db)
        except Exception:
            db.rollback()  # never let the next account commit this one's leftovers
            raise
        if outcome.get("created") and channel_stock_service.is_master(db, account.tenant_id):
            channel_stock_service.kick(account.tenant_id)
        return outcome

    try:
        results = run_due_accounts(list(states.values()), sync_one)
    except Exception:  # noqa: BLE001 - the background loop must keep working
        db.rollback()
        log.exception("amazon auto sync failed")
        return []
    for state in states.values():
        if state.backoff_until:
            _backoff_until[state.account_id] = state.backoff_until
        else:
            _backoff_until.pop(state.account_id, None)
    for result in results:
        if not result["ok"]:
            db.rollback()  # a failed account must not poison the session
            log.warning("amazon auto sync for %s: %s", result["account_id"],
                        "rate limited" if result.get("rate_limited")
                        else result.get("error"))
    return results
