"""One stock for every sales channel: NettoDesk's number is the real one.

A sale on eBay, Shopify or Amazon lowers the NettoDesk stock (the order import does that);
this service then puts the new number on every other listing of the product. Switched on by
the seller (Tenant.stock_sync_enabled) and only at work with two or more connected accounts;
with eBay alone, live_sync.py keeps following eBay as before.

One run: read every listing's quantity, import the orders, then write what differs. In that
order a sale that comes in between is already counted when the numbers are written.

Never sell a piece twice: if a channel shows fewer pieces than we left there and no order
explains it, somebody has probably just bought it (an Amazon order waiting for payment, an
order list lagging behind). Those pieces are "pending": they are kept back on all channels
until the order arrives, the pieces come back, or PENDING_DAYS have passed.

Not covered: eBay listings with variations and goods in Amazon's own warehouse.
"""

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, inspect, text
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models.amazon_account import AmazonAccount
from app.models.channel_stock import ChannelStock
from app.models.ebay_account import EbayAccount
from app.models.product import Product
from app.models.shopify_account import ShopifyAccount
from app.models.stock_movement import StockMovement
from app.models.tenant import Tenant

log = logging.getLogger("channel_stock")

LOOP_SECONDS = 180       # Amazon allows about one order query every three minutes
AMAZON_ORDERS_EVERY = timedelta(seconds=LOOP_SECONDS - 10)
SETTLE = timedelta(minutes=15)   # a channel may still show the old number for this long
RETRY = timedelta(hours=1)
PENDING_DAYS = 7
CHANNELS = {"ebay": EbayAccount, "shopify": ShopifyAccount, "amazon": AmazonAccount}
NAMES = {"ebay": "eBay", "shopify": "Shopify", "amazon": "Amazon"}
SALE_REASON = {"ebay": "ebay_sync", "shopify": "shopify_sync", "amazon": "amazon_sync"}


@dataclass
class Listing:
    channel: str
    account: object
    ref: str
    product: Product
    quantity: int
    handle: dict = field(default_factory=dict)
    unsupported: str | None = None


def connected(db: Session, tenant_id) -> list[tuple[str, object]]:
    """Includes accounts whose connection broke: people still buy there, so the seller must
    see that the channel is not being kept in step."""
    return [(channel, account) for channel, model in CHANNELS.items()
            for account in db.query(model).filter(model.tenant_id == tenant_id, model.status.in_(("CONNECTED", "ERROR")))]


def is_master(db: Session, tenant_id) -> bool:
    """NettoDesk decides the quantities (instead of following eBay)."""
    on = db.query(Tenant.stock_sync_enabled).filter(Tenant.id == tenant_id).scalar()
    return bool(on) and len(connected(db, tenant_id)) >= 2


# ------------------------------------------------------------ the arithmetic

def seen_quantity(row: ChannelStock, shown: int, now: datetime) -> tuple[int, int]:
    """(pieces that went missing since the last look, what is really there now).
    Shortly after we changed a number the channel may still show the old one; the
    difference is then counted from the old number. Forgets the old number once the new
    one has shown up, or when it should have by now (then the number is sent again)."""
    if row.pushed_at and row.quantity_before is not None \
            and abs(shown - row.quantity_before) < abs(shown - row.quantity):
        missing = row.quantity_before - shown
        if now - row.pushed_at <= SETTLE:
            return missing, max(0, row.quantity - missing)
        row.pushed_at = row.quantity_before = None
        return missing, shown
    row.pushed_at = row.quantity_before = None
    return row.quantity - shown, shown


def still_pending(before: int, missing: int, sold_here: int, taken_out: int) -> int:
    """missing: gone from the channel's listings; sold_here: orders of this channel imported
    meanwhile; taken_out: pieces the seller removed in NettoDesk (explains a change made on both sides)."""
    if missing > 0:
        missing = max(0, missing - taken_out)
    return max(0, before + missing - sold_here)


# ------------------------------------------------------------------- reading

def _read(db: Session, tenant_id, channel: str, account) -> list[Listing]:
    from app.services import amazon_listing_service, ebay_listing_service, ebay_stock_service, shopify_service
    if account.status == "ERROR":
        raise ValueError("Verbindung gestört – bitte neu verbinden.")
    if channel == "ebay":
        found = ebay_stock_service.match(db, tenant_id, ebay_listing_service.fetch_active_listings(account, db))[1]
        return [Listing(channel, account, listing["item_id"], product, listing["available"],
                        unsupported="Angebot mit Varianten: Menge bitte bei eBay pflegen." if listing.get("variations") else None)
                for product, matches in found.values() for listing in matches]
    products = {p.sku: p for p in db.query(Product).filter(
        Product.tenant_id == tenant_id, Product.active.is_(True), Product.unlisted.is_(False),
        Product.merged_into.is_(None))}
    rows = shopify_service.read_stock(account) if channel == "shopify" else amazon_listing_service.read_stock(account, db)
    return [Listing(channel, account, f"{account.id}:{row['ref']}"[:150], products[row["sku"]], row["quantity"], row, row.get("unsupported"))
            for row in rows if row["sku"] in products]


def _import_orders(db: Session, tenant_id, channel: str, account, looked_before: bool) -> int:
    from app.services import amazon_service, ebay_order_service, shopify_service
    if channel == "amazon" and looked_before and account.last_sync_at \
            and datetime.now(timezone.utc) - account.last_sync_at < AMAZON_ORDERS_EVERY:
        return 0  # a sale in between shows in the listing's quantity and is kept back as pending
    service = {"ebay": ebay_order_service, "shopify": shopify_service, "amazon": amazon_service}[channel]
    return service.sync_orders(account, tenant_id, db)["created"]


def _write(db: Session, channel: str, account, changes: list[tuple[Listing, int]]) -> dict[str, str | None]:
    """{listing ref: None if taken over, else the error}"""
    from app.services import amazon_listing_service, ebay_listing_service, shopify_service
    try:
        if channel == "ebay":
            return ebay_listing_service.revise_listings(account, db, [(l.ref, None, quantity) for l, quantity in changes])
        rows = [{**l.handle, "shop_quantity": l.quantity, "new_price": None, "new_quantity": quantity, "errors": []}
                for l, quantity in changes]
        if channel == "shopify":
            shopify_service.apply_push(account, rows)
        else:
            amazon_listing_service.apply_push(account, db, rows)
        return {l.ref: "; ".join(row["errors"]) or None for (l, _), row in zip(changes, rows)}
    except Exception as exc:  # noqa: BLE001 - one channel must not stop the others
        db.rollback()
        return {l.ref: str(exc)[:300] or "Fehler" for l, _ in changes}


# ------------------------------------------------------------------- one run

def preview(db: Session, tenant_id) -> dict:
    """What switching it on would change. Reads the channels, writes nothing anywhere."""
    items, errors = [], []
    for channel, account in connected(db, tenant_id):
        try:
            listings = _read(db, tenant_id, channel, account)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            errors.append(f"{NAMES[channel]}: {str(exc)[:200]}")
            continue
        items += [{"channel": channel, "title": l.product.title, "sku": l.product.sku, "quantity": l.quantity,
                   "stock": max(0, l.product.stock_quantity), "unsupported": l.unsupported}
                  for l in listings if l.unsupported or l.quantity != max(0, l.product.stock_quantity)]
    items.sort(key=lambda i: (i["title"].lower(), i["channel"]))
    return {"items": items, "errors": errors}


def run(db: Session, tenant_id, release_pending: bool = False) -> dict:
    """release_pending: the seller says that nothing is outstanding; every channel gets the full stock."""
    from app.services import live_sync
    with live_sync.lock_for(tenant_id):  # no other import may book the same order
        if not is_master(db, tenant_id):
            return {"ran": False, "changed": 0, "failed": 0, "errors": []}
        return _run_locked(db, tenant_id, release_pending)


def _run_locked(db: Session, tenant_id, release_pending: bool) -> dict:
    accounts = connected(db, tenant_id)
    errors, listings, unread = [], [], set()
    for channel, account in accounts:
        try:
            listings += _read(db, tenant_id, channel, account)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            unread.add(channel)
            errors.append(f"{NAMES[channel]}: {str(exc)[:200]}")
    looked = {c for (c,) in db.query(ChannelStock.channel).filter(ChannelStock.tenant_id == tenant_id).distinct()}
    uncounted = set()  # channels whose latest sales may be missing in NettoDesk's stock
    for channel, account in accounts:
        try:
            if account.status == "ERROR":  # broke since the listings were read, or was broken before
                raise ValueError("Verbindung gestört – bitte neu verbinden.")
            _import_orders(db, tenant_id, channel, account, channel in looked)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            uncounted.add(channel)
            if channel in unread:
                continue  # already reported
            errors.append(f"{NAMES[channel]}-Bestellungen: {str(exc)[:200]}")

    # A channel with an account that could not be read is left out completely: its numbers are incomplete.
    listings = [l for l in listings if l.channel not in unread]
    now = datetime.now(timezone.utc)
    db.expire_all()
    # The database's clock, the same one that stamps the stock movements.
    stamp = db.execute(text("SELECT clock_timestamp()")).scalar()
    products = {p.id: p for p in db.query(Product).filter(Product.id.in_({inspect(l.product).identity[0] for l in listings}))}
    rows = {(r.channel, r.listing_ref): r for r in db.query(ChannelStock).filter(ChannelStock.tenant_id == tenant_id)}
    by_product: dict = {}
    for listing in listings:
        by_product.setdefault(inspect(listing.product).identity[0], {}).setdefault(listing.channel, []).append(listing)

    held = {}  # (product, channel) kept from channels that could not be read this time
    for row in rows.values():
        if row.channel in unread and row.status != "unsupported":
            held[(row.product_id, row.channel)] = row.pending
    there: dict[str, int] = {}
    todo: dict = {}
    for product_id, channels in by_product.items():
        if product_id not in products:
            continue  # deleted meanwhile
        stock = products[product_id].stock_quantity
        # A listing seen for the first time on a channel whose orders are missing: a low number there
        # may be a sale nobody counted yet. Nothing is raised until the orders could be read.
        only_lower = False
        for channel in uncounted & channels.keys():
            group = [l for l in channels[channel] if l.unsupported or (channel, l.ref) in rows]
            only_lower = only_lower or len(group) < len(channels[channel])
            channels[channel] = group
        pending_total = sum(n for (pid, _), n in held.items() if pid == product_id)
        for channel, group in channels.items():
            pending = 0
            known = [(l, rows[(channel, l.ref)]) for l in group if (channel, l.ref) in rows and not l.unsupported]
            for l in group:
                there[(channel, l.ref)] = l.quantity
            if known:
                missing = 0
                for l, row in known:
                    gone, there[(channel, l.ref)] = seen_quantity(row, l.quantity, now)
                    missing += gone
                first = known[0][1]
                sold, out = _moved_since(db, tenant_id, product_id, channel, first.checked_at, first.stock_seen - stock)
                pending = 0 if release_pending else still_pending(max(r.pending for _, r in known), missing, sold, out)
                since = first.pending_since if first.pending and first.pending_since else now
                if pending and now - since > timedelta(days=PENDING_DAYS):
                    pending = 0
            else:
                since = now
            pending_total += pending
            for l in group:
                row = _remember(db, rows, tenant_id, l, there[(channel, l.ref)])
                row.product_id, row.stock_seen, row.checked_at = product_id, stock, stamp
                row.pending, row.pending_since = pending, since if pending else None
        target = max(0, stock - pending_total)
        for group in channels.values():
            for l in group:
                row = rows[(l.channel, l.ref)]
                if l.unsupported or row.quantity == target or (only_lower and target > row.quantity):
                    continue
                if row.tried_quantity == target and row.tried_at and now - row.tried_at < RETRY and not release_pending:
                    continue
                todo.setdefault((l.channel, l.account.id), (l.channel, l.account, []))[2].append((l, target))
    for key, row in list(rows.items()):
        if key not in there and row.channel not in unread:
            db.delete(row)  # listing ended or no longer ours
    db.commit()

    changed = failed = 0
    for channel, account, changes in todo.values():
        answers = _write(db, channel, account, changes)
        for l, target in changes:
            row, error = rows[(channel, l.ref)], answers.get(l.ref, "Keine Antwort.")
            if error is None:
                row.quantity_before, row.quantity, row.pushed_at = row.quantity, target, now
                row.status, row.message, row.tried_quantity, row.tried_at = "ok", None, None, None
                changed += 1
            else:
                row.status, row.message, row.tried_quantity, row.tried_at = "failed", error[:300], target, now
                failed += 1
        db.commit()
    tenant = db.get(Tenant, tenant_id)
    tenant.stock_sync_at, tenant.stock_sync_error = now, "; ".join(errors)[:500] or None
    db.commit()
    return {"ran": True, "changed": changed, "failed": failed, "errors": errors}


def _moved_since(db: Session, tenant_id, product_id, channel: str, since: datetime, less: int) -> tuple[int, int]:
    """(pieces sold through this channel, pieces the seller took out) since then.
    less: by how much the stock went down; what no channel sold, the seller took out."""
    sold = everywhere = 0
    for reason, pieces in db.query(StockMovement.reason, func.sum(StockMovement.quantity_change)).filter(
            StockMovement.tenant_id == tenant_id, StockMovement.product_id == product_id,
            StockMovement.quantity_change < 0, StockMovement.created_at > since,
            StockMovement.reason.in_(SALE_REASON.values())).group_by(StockMovement.reason):
        everywhere -= int(pieces)
        if reason == SALE_REASON[channel]:
            sold = -int(pieces)
    return sold, max(0, less - everywhere)


def _remember(db: Session, rows: dict, tenant_id, l: Listing, quantity: int) -> ChannelStock:
    row = rows.get((l.channel, l.ref))
    if row is None:
        row = rows[(l.channel, l.ref)] = ChannelStock(tenant_id=tenant_id, channel=l.channel, listing_ref=l.ref, status="ok")
        db.add(row)
    row.quantity = quantity
    if l.unsupported:
        row.status, row.message = "unsupported", l.unsupported
    elif row.status == "unsupported" or (row.status == "failed" and quantity == row.tried_quantity):
        row.status, row.message, row.tried_quantity = "ok", None, None
    return row


# ---------------------------------------------------------------- background

_kick_lock = threading.Lock()
_kicked: set = set()


def kick(tenant_id) -> None:
    """Soon, without keeping the seller waiting (something was sold or changed in NettoDesk)."""
    if not settings.background_jobs_enabled:
        return

    with _kick_lock:
        if tenant_id in _kicked:
            return
        _kicked.add(tenant_id)

    def work():
        time.sleep(2)  # several changes in a row share one run
        with _kick_lock:
            _kicked.discard(tenant_id)
        try:
            with SessionLocal() as db:
                run(db, tenant_id)
        except Exception as exc:  # noqa: BLE001 - the next round tries again
            log.warning("stock run failed for %s: %r", tenant_id, exc)

    threading.Thread(target=work, daemon=True, name="channel-stock-now").start()


def run_all() -> None:
    with SessionLocal() as db:
        tenants = [t for (t,) in db.query(Tenant.id).filter(Tenant.stock_sync_enabled.is_(True), Tenant.status == "active")]
    for tenant_id in tenants:
        try:
            with SessionLocal() as db:
                run(db, tenant_id)
        except Exception as exc:  # noqa: BLE001 - one seller must not stop the others
            log.warning("stock run failed for %s: %r", tenant_id, exc)


def start() -> None:
    if not settings.background_jobs_enabled:
        return

    def loop():
        while True:
            time.sleep(LOOP_SECONDS)
            try:
                run_all()
            except Exception as exc:  # noqa: BLE001
                log.warning("stock loop: %r", exc)

    threading.Thread(target=loop, daemon=True, name="channel-stock").start()
