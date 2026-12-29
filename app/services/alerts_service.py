"""
Things the seller should act on, worked out on demand from data we already have.
Nothing is stored: an alert disappears once its cause is gone. The morning e-mail
(alert_email_service.py) sends the same list.

"items" are the texts, "links" (same order) the page showing exactly that order, product,
listing or connection; "link" opens everything the alert is about.
"""

from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.models.amazon_account import AmazonAccount
from app.models.channel_stock import ChannelStock
from app.models.ebay_account import EbayAccount
from app.models.ebay_inquiry import EbayInquiry
from app.models.ebay_return import EbayReturn
from app.models.internetmarke import LOW_BALANCE_CENTS, InternetmarkeAccount
from app.models.order import Order, OrderItem
from app.models.product import Product
from app.models.seller_watch import (SellerDay, SellerListing, SellerListingDay, TrackedItem, TrackedItemDay,
                                     WatchedItem, WatchedSeller)
from app.models.shopify_account import ShopifyAccount
from app.services import ebay_return_service, listing_group_service, order_money, print_problems_service

SALES_WINDOW_DAYS = 30     # basis for "how fast does this sell"
LOW_STOCK_DAYS = 14        # warn when the stock lasts no longer than this
SHIP_AFTER_HOURS = 24      # an order this old should have been shipped
SHIP_WINDOW_DAYS = 14      # older ones are more likely unsynced history than forgotten parcels
TOKEN_WARNING_DAYS = 30
MAX_ITEMS = 5              # per alert in the e-mail
MAX_ITEMS_PAGE = 50        # per alert behind the bell
RETURN_URGENT_HOURS = 48    # a return or inquiry that has to be answered this soon is critical
WATCH_RECENT_DAYS = 2      # watch alerts only for what the last two nightly reads found
SPIKE_MIN_SOLD = 5
WEAK_LISTING_DAYS = 7      # warn this long before a listing ends / renews (insertion fee)
WEAK_LISTING_URGENT_DAYS = 3
WEAK_LISTING_MAX_SOLD = 2  # "weak": at most this many units sold in SALES_WINDOW_DAYS         # a watched seller's listing that sold at least this many since the read before
BERLIN = ZoneInfo("Europe/Berlin")
SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}


def _alert(kind: str, severity: str, title: str, items: list[tuple[str, str]], link: str) -> dict:
    """items: (text, link to exactly that thing)."""
    return {"type": kind, "severity": severity, "title": title, "count": len(items),
            "items": [text for text, _ in items], "links": [target for _, target in items], "link": link}


def _listed(kind: str, severity: str, title: str, items: list[tuple[str, object]], page: str, name: str) -> dict:
    """An alert about orders or products: each has its own link, the alert's link shows all of them."""
    return _alert(kind, severity, title, [(text, f"{page}?{name}={key}") for text, key in items],
                  f"{page}?{name}=" + ",".join(str(key) for _, key in items[:MAX_ITEMS_PAGE]))


def _short(text: str) -> str:
    return text if len(text) <= 70 else text[:69] + "…"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _euro(value) -> str:
    return f"{value:.2f} €".replace(".", ",")


def _watch_alerts(db: Session, tenant_id, now: datetime) -> list[dict]:
    """Price changes of watched products, and watched sellers' listings that suddenly sold a lot."""
    since = now.astimezone(BERLIN).date() - timedelta(days=WATCH_RECENT_DAYS)
    alerts = []

    changes = []
    for (legacy_id,) in db.query(WatchedItem.legacy_item_id).filter(WatchedItem.tenant_id == tenant_id).all():
        last_two = (db.query(TrackedItemDay.day, TrackedItemDay.price)
                    .filter(TrackedItemDay.legacy_item_id == legacy_id, TrackedItemDay.price.isnot(None))
                    .order_by(TrackedItemDay.day.desc()).limit(2).all())
        if len(last_two) < 2 or last_two[0].day < since or last_two[0].price == last_two[1].price:
            continue
        new, old = last_two[0].price, last_two[1].price
        title = db.query(TrackedItem.title).filter(TrackedItem.legacy_item_id == legacy_id).scalar() or legacy_id
        change = (new - old) / old * 100 if old else 0
        changes.append((-abs(change), f"{_short(title)}: {_euro(old)} → {_euro(new)} ({change:+.0f} %)",
                        "market-research.html?" + urlencode({"item": legacy_id})))
    if changes:
        alerts.append(_alert("competitor_price", "warning", "Preisänderung bei beobachteten Produkten",
                             [(text, link) for _, text, link in sorted(changes)],
                             "market-research.html#item-watch-section"))

    spikes = []
    for (seller,) in db.query(WatchedSeller.seller).filter(WatchedSeller.tenant_id == tenant_id).all():
        last = (db.query(SellerDay).filter(SellerDay.seller == seller, SellerDay.is_baseline.is_(False))
                .order_by(SellerDay.day.desc()).first())
        if last is None or last.day < since:
            continue
        rows = (db.query(SellerListingDay.item_id, SellerListingDay.sold_delta)
                .filter(SellerListingDay.seller == seller, SellerListingDay.day == last.day,
                        SellerListingDay.sold_delta >= SPIKE_MIN_SOLD)
                .order_by(SellerListingDay.sold_delta.desc()).limit(MAX_ITEMS).all())
        days = f" in {last.days_covered} Tg." if (last.days_covered or 1) > 1 else " an einem Tag"
        for item_id, sold in rows:
            title = db.query(SellerListing.title).filter(SellerListing.seller == seller,
                                                         SellerListing.item_id == item_id).scalar() or item_id
            spikes.append((-sold, f"{seller}: {_short(title)} – {sold} verkauft{days}",
                           "market-research.html?" + urlencode({"seller": seller, "listing": title})))
    if spikes:
        alerts.append(_alert("seller_spike", "info", "Starke Verkäufe bei beobachteten Händlern",
                             [(text, link) for _, text, link in sorted(spikes)],
                             "market-research.html#watch-section"))
    return alerts


def _return_alerts(db: Session, tenant_id, now: datetime) -> list[dict]:
    """Returns at eBay that wait for the seller; after the deadline eBay may decide for the buyer."""
    rows = (db.query(EbayReturn, Order.external_order_ref)
            .join(EbayAccount, EbayAccount.id == EbayReturn.ebay_account_id)
            .outerjoin(Order, Order.id == EbayReturn.order_id)
            .filter(EbayReturn.tenant_id == tenant_id, EbayAccount.status == "CONNECTED",
                    EbayReturn.respond_by.isnot(None), EbayReturn.refund_sent_at.is_(None))
            .order_by(EbayReturn.respond_by).all())
    if not rows:
        return []
    items = []
    for row, ref in rows:
        what = ebay_return_service.DUE.get(row.activity_due, "Antwort nötig")
        until = _aware(row.respond_by).astimezone(BERLIN)
        items.append((f"{ref or 'Rückgabe ' + row.return_id}: {what} bis {until:%d.%m. %H:%M}",
                      "ebay-tools.html?" + urlencode({"tab": "cases", "return": row.return_id})))
    urgent = _aware(rows[0][0].respond_by) - now <= timedelta(hours=RETURN_URGENT_HOURS)
    return [_alert("return_due", "critical" if urgent else "warning", "Rückgaben warten auf dich", items,
                   "ebay-tools.html?tab=cases")]


def _inquiry_alerts(db: Session, tenant_id, now: datetime) -> list[dict]:
    """Buyers who miss their parcel and asked through eBay; unanswered, eBay may decide for them."""
    rows = (db.query(EbayInquiry, Order.external_order_ref)
            .join(EbayAccount, EbayAccount.id == EbayInquiry.ebay_account_id)
            .outerjoin(Order, Order.id == EbayInquiry.order_id)
            .filter(EbayInquiry.tenant_id == tenant_id, EbayAccount.status == "CONNECTED")
            .order_by(EbayInquiry.respond_by.asc().nulls_last()).all())
    if not rows:
        return []
    items = []
    for row, ref in rows:
        until = f" bis {_aware(row.respond_by).astimezone(BERLIN):%d.%m. %H:%M}" if row.respond_by else ""
        items.append((f"{ref or 'Anfrage ' + row.inquiry_id}: Artikel nicht erhalten, bitte antworten{until}",
                      "ebay-tools.html?" + urlencode({"tab": "cases", "inquiry": row.inquiry_id})))
    first = rows[0][0].respond_by
    urgent = first is not None and _aware(first) - now <= timedelta(hours=RETURN_URGENT_HOURS)
    return [_alert("inquiry_due", "critical" if urgent else "warning", "Käufer vermissen ihre Ware", items,
                   "ebay-tools.html?tab=cases")]


def _portokasse_alerts(db: Session, tenant_id, now: datetime) -> list[dict]:
    """Stamps that could not be bought for lack of Portokasse balance, and a
    balance that is about to run dry. Both disappear once the seller tops up
    (the waiting stamps are then bought by themselves)."""
    account = db.query(InternetmarkeAccount).filter(
        InternetmarkeAccount.tenant_id == tenant_id).first()
    if account is None:
        return []
    waiting = (db.query(Order).filter(Order.tenant_id == tenant_id,
                                      Order.postage_waiting_since.isnot(None),
                                      Order.status.in_(("new", "ready_to_print")))
               .order_by(Order.postage_waiting_since.asc()).all())
    if waiting:
        how = ("wird automatisch gekauft und gedruckt, sobald es geht – Grund steht bei der Bestellung"
               if account.print_mode == "auto"
               else "wartet – bei den Bestellungen „Jetzt versuchen“ klicken")
        return [_listed("portokasse_waiting", "critical",
                        "Briefmarken warten auf den automatischen Kauf",
                        [(f"{order.external_order_ref or 'Bestellung'}: Marke {how}", str(order.id))
                         for order in waiting],
                        "orders.html", "order")]
    if (account.wallet_cents is not None and account.wallet_cents < LOW_BALANCE_CENTS
            and account.wallet_checked_at is not None
            and _aware(account.wallet_checked_at) >= now - timedelta(days=7)):
        return [_alert("portokasse_low", "warning", "Portokasse-Guthaben wird knapp",
                       [(f"Guthaben: {_euro(account.wallet_cents / 100)} – bitte aufladen, damit "
                         "Briefmarken weiter automatisch gekauft werden können.", "settings.html")],
                       "settings.html")]
    return []


def _print_problem_alert(db: Session, tenant_id, now: datetime) -> list[dict]:
    """Automatic printing is stuck: the reason and the one step that fixes
    it, each waiting order linked. Opens and closes by itself with the
    problem (print_problems_service.py); the seller is also pushed once."""
    problem = print_problems_service.problem_for_tenant(db, tenant_id, now)
    if problem is None:
        return []
    items = [(f"{ref}: {problem['reason']} {problem['hint']}", order_id)
             for ref, order_id in zip(problem["order_refs"], problem["order_ids"])]
    if not items:  # only failed print jobs, no waiting order row to link
        items = [(f"{problem['reason']} {problem['hint']}", "orders.html")]
        return [_alert("print_problem", "critical", "Automatischer Druck hängt",
                       items, "orders.html")]
    return [_listed("print_problem", "critical", "Automatischer Druck hängt",
                    items, "orders.html", "order")]


def build_alerts(db: Session, tenant_id, now: datetime | None = None, max_items: int = MAX_ITEMS) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    sold_at = func.coalesce(Order.ordered_at, Order.created_at)
    orders = (
        db.query(Order)
        .options(joinedload(Order.items).joinedload(OrderItem.product))
        .filter(Order.tenant_id == tenant_id, Order.status != "canceled",
                sold_at >= now - timedelta(days=SALES_WINDOW_DAYS))
        .all()
    )
    alerts = []

    # Orders waiting to be shipped.
    waiting = []
    for order in orders:
        age = now - _aware(order.ordered_at or order.created_at)
        if (order.status in ("new", "ready_to_print", "printed")
                and timedelta(hours=SHIP_AFTER_HOURS) <= age <= timedelta(days=SHIP_WINDOW_DAYS)
                and not order_money.fully_refunded(order)):
            waiting.append((age, order.external_order_ref or "ohne Referenz", str(order.id)))
    if waiting:
        waiting.sort(reverse=True)
        alerts.append(_listed("unshipped", "critical", "Bestellungen warten auf den Versand",
                              [(f"{ref} (seit {age.days} Tg.)", key) for age, ref, key in waiting],
                              "orders.html", "order"))

    alerts += _return_alerts(db, tenant_id, now)
    alerts += _inquiry_alerts(db, tenant_id, now)
    print_problem = _print_problem_alert(db, tenant_id, now)
    alerts += print_problem
    # The print-problem alert already names the waiting stamps with their
    # reason; the older waiting alert would only repeat it.
    alerts += [a for a in _portokasse_alerts(db, tenant_id, now)
               if not (print_problem and a["type"] == "portokasse_waiting")]

    # Connections that stopped working or are about to.
    broken, expiring = [], []
    for label, model, name in (("eBay", EbayAccount, "ebay_user_id"), ("Shopify", ShopifyAccount, "shop_domain"),
                               ("Amazon", AmazonAccount, "seller_id")):
        for account in db.query(model).filter(model.tenant_id == tenant_id).all():
            who = f"{label}: {getattr(account, name) or 'Konto'}"
            link = f"dashboard.html#{label.lower()}-connection"
            if account.status == "ERROR":
                broken.append((who, link))
            expires = getattr(account, "refresh_token_expires_at", None)
            if account.status == "CONNECTED" and expires:
                left = _aware(expires) - now
                if left <= timedelta(days=TOKEN_WARNING_DAYS):
                    expiring.append((f"{who} (noch {max(left.days, 0)} Tg.)", link))
    if broken:
        alerts.append(_alert("connection_error", "critical", "Verbindung gestört – bitte neu verbinden",
                             broken, broken[0][1]))
    if expiring:
        alerts.append(_alert("connection_expiring", "warning", "Verbindung läuft bald ab", expiring, expiring[0][1]))

    # Stock, judged by what actually sold.
    sold: dict = {}
    for order in orders:
        for item in order.items:
            if item.product_id:
                sold[item.product_id] = sold.get(item.product_id, 0) + item.quantity
    products = listing_group_service.without_duplicate_parents(
        db.query(Product).filter(Product.tenant_id == tenant_id, Product.active.is_(True),
                                 Product.unlisted.is_(False), Product.ebay_ended_at.is_(None),
                                 Product.merged_into.is_(None)).all())
    empty, low = [], []
    for product in products:
        units = sold.get(product.id, 0)
        if not units:
            continue
        if product.stock_quantity <= 0:
            empty.append((-units, f"{_short(product.title)} ({units} verkauft in {SALES_WINDOW_DAYS} Tg.)",
                          str(product.id)))
        else:
            days_left = product.stock_quantity * SALES_WINDOW_DAYS / units
            if days_left <= LOW_STOCK_DAYS:
                low.append((days_left, f"{_short(product.title)} ({product.stock_quantity} Stück, "
                                       f"reicht ca. {max(int(days_left), 1)} Tg.)", str(product.id)))
    if empty:
        alerts.append(_listed("out_of_stock", "critical", "Verkaufsstarke Artikel sind ausverkauft",
                              [(text, key) for _, text, key in sorted(empty)], "products.html", "product"))
    if low:
        alerts.append(_listed("low_stock", "warning", "Bestand wird bald knapp",
                              [(text, key) for _, text, key in sorted(low)], "products.html", "product"))

    # Listings that end / renew soon (renewal costs an insertion fee) but barely
    # sell: warn in time to change price, pictures, title or end the listing.
    # Computed on demand like every alert, so it shows from 7 days before the
    # end, turns critical at 3 days, and disappears once renewed or ended -
    # no stored state, no repeated notifications. Variation products of one
    # listing count together and warn once.
    weak_soon, weak_later = [], []
    by_listing: dict = {}
    for product in products:
        end = getattr(product, "ebay_listing_end_at", None)
        if not end:
            continue
        left = _aware(end) - now
        if not timedelta(0) < left <= timedelta(days=WEAK_LISTING_DAYS):
            continue
        key = product.ebay_item_id or str(product.id)
        entry = by_listing.setdefault(key, {"product": product, "left": left, "end": _aware(end), "sold": 0})
        entry["sold"] += sold.get(product.id, 0)
    for entry in by_listing.values():
        if entry["sold"] > WEAK_LISTING_MAX_SOLD:
            continue
        product, left = entry["product"], entry["left"]
        days = max(left.days + (1 if left.seconds else 0), 1)
        until = entry["end"].astimezone(BERLIN)
        # A variation product's title carries its colour suffix; the
        # listing itself is named without it.
        title = product.title
        if product.ebay_item_id and sum(1 for p in products
                                        if p.ebay_item_id == product.ebay_item_id) > 1:
            title = title.split(" – ")[0]
        text = (f"{_short(title)}: endet in {days} Tg. ({until:%d.%m.}), "
                f"nur {entry['sold']} verkauft in {SALES_WINDOW_DAYS} Tg. – "
                f"Preis/Bilder/Titel ändern oder vor der Verlängerung beenden")
        target = (text, f"products.html?product={product.id}&weak=1")
        (weak_soon if left <= timedelta(days=WEAK_LISTING_URGENT_DAYS) else weak_later).append((left, target))
    for kind, severity, rows in (("weak_listing_soon", "critical", weak_soon),
                                 ("weak_listing", "warning", weak_later)):
        if rows:
            items = [target for _, target in sorted(rows, key=lambda row: row[0])]
            alerts.append(_alert(kind, severity,
                                 "Angebote mit schwachen Verkäufen enden bald (Verlängerung kostet Gebühr)",
                                 items, items[0][1]))

    refused = db.query(Product.title, Product.id, ChannelStock.message).join(
        ChannelStock, ChannelStock.product_id == Product.id).filter(
        ChannelStock.tenant_id == tenant_id, ChannelStock.status == "failed").all()
    if refused:
        alerts.append(_listed("stock_sync_failed", "critical", "Menge auf einem Kanal nicht angenommen",
                              [(f"{_short(title)}: {message or ''}", str(key)) for title, key, message in refused],
                              "products.html", "product"))

    # Orders that lost money (only where every cost is known).
    losses = []
    for order in orders:
        if order.items and all(item.purchase_price is not None for item in order.items):
            result = order_money.profit(order)
            if result < 0:
                losses.append((result, order.external_order_ref or "ohne Referenz", str(order.id)))
    if losses:
        alerts.append(_listed("loss", "warning", f"Bestellungen mit Verlust (letzte {SALES_WINDOW_DAYS} Tage)",
                              [(f"{ref}: {result:.2f} €".replace(".", ","), key) for result, ref, key in sorted(losses)],
                              "orders.html", "order"))

    # Without a purchase price there is no real profit figure.
    no_cost = [(_short(p.title), str(p.id)) for p in products
               if p.purchase_price is None and (p.stock_quantity > 0 or p.id in sold)]
    if no_cost:
        alerts.append(_listed("missing_cost", "info", "Einkaufspreis fehlt – Gewinn ist unvollständig",
                              no_cost, "products.html", "product"))

    alerts += _watch_alerts(db, tenant_id, now)
    for alert in alerts:
        alert["items"], alert["links"] = alert["items"][:max_items], alert["links"][:max_items]
    return sorted(alerts, key=lambda a: SEVERITY_ORDER[a["severity"]])
