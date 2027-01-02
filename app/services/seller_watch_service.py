"""
Seller watch: reads all active listings of a seller plus eBay's cumulative
"sold" estimate per listing, and stores the day's difference
(see app/models/seller_watch.py).

eBay Browse API only (app-level token, same as market research):
- item_summary/search with the seller filter lists the listings. A keyword or
  a category is required; "*" is refused for big sellers. So one pass uses the
  common-word OR list, and further passes go through every category that
  pass reported (category_ids without a keyword), which also finds listings
  whose titles contain none of the common words.
- getItems (20 listings per call) returns estimatedAvailabilities, i.e. the
  sold total. Listings with variations need get_items_by_item_group instead.

A night is labelled with the day that just ended: a read at 00:05 on the 10th
is stored as the 9th. The first read of a seller is a baseline: sales can only
be computed from the second read on.
"""

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal, engine
from app.models.seller_watch import (
    SellerDay, SellerListing, SellerListingDay, TrackedItem, TrackedItemDay, WatchedItem, WatchedSeller,
)
from app.services import ebay_browse_service as browse

log = logging.getLogger("seller_watch")

BERLIN = ZoneInfo("Europe/Berlin")
PAGE = 200  # Browse API maximum per search call
BATCH = 20  # Browse API maximum item ids per getItems call
# Full answers held in memory at the same time during one seller read.
WORKERS = 2
# The nightly loop starts after this time (Berlin) and checks every few minutes.
NIGHT_START_MINUTES = 5
LOOP_SECONDS = 5 * 60
RETRY_AFTER_FAIL_SECONDS = 6 * 60 * 60  # a failed shop read is retried at most a few times a day
MAX_ATTEMPTS_PER_DAY = 3  # per seller/item and label day, however often the loop ticks or restarts
# Postgres advisory lock id, so two app processes never read the same night twice.
LOCK_ID = 74631902
# One seller is read at a time, however many are added at once: an answer with
# 20 full listings is large, and reading a shop with 244 listings with six
# parallel calls ran the server out of its 512 MB (16.12.2026).
_reading = threading.Lock()

# The only fields used from eBay's answers. Everything else (descriptions, item
# specifics, shipping) is dropped while the answer is being parsed.
_USED_FIELDS = frozenset((
    "itemSummaries", "items", "total", "refinement", "categoryDistributions", "categoryId",
    "itemId", "legacyItemId", "itemGroupType", "itemGroupHref", "title", "itemWebUrl", "itemCreationDate",
    "seller", "username", "price", "value", "currency", "image", "imageUrl",
    "estimatedAvailabilities", "estimatedSoldQuantity", "estimatedAvailableQuantity",
))


def normalize_seller(name: str) -> str:
    return (name or "").strip().lower()


def berlin_now() -> datetime:
    return datetime.now(BERLIN)


def label_day(now: datetime | None = None) -> date:
    """The day a read taken now is stored under: always yesterday (Berlin)."""
    return (now or berlin_now()).date() - timedelta(days=1)


def _dec(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


# ---------------------------------------------------------------- eBay reads


def _get(path: str, params: dict, token: str, marketplace: str) -> httpx.Response:
    base_url = browse.EBAY_BROWSE_BASE[settings.ebay_environment]
    return browse.ebay_get(
        f"{base_url}{path}",
        headers={"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": marketplace},
        params=params,
        timeout=30.0,
    )


_bytes_read = 0  # eBay answer bytes since the last snapshot log line


def _data(resp: httpx.Response) -> dict:
    """The answer's JSON, reduced to _USED_FIELDS."""
    global _bytes_read
    _bytes_read += len(getattr(resp, "content", b"") or b"")
    return resp.json(object_hook=lambda obj: {k: v for k, v in obj.items() if k in _USED_FIELDS})


def _search_all_pages(seller: str, token: str, marketplace: str, limit: int, *, q: str | None = None,
                      category_id: str | None = None, want_categories: bool = False) -> tuple[list[dict], list[str]]:
    """All pages of one search. Returns (item summaries, category ids reported by eBay)."""
    items: list[dict] = []
    categories: list[str] = []
    offset = 0
    while offset < browse.MAX_BROWSE_OFFSET and len(items) < limit:
        params = {"filter": f"sellers:{{{seller}}}", "limit": PAGE}
        if q:
            params["q"] = q
        if category_id:
            params["category_ids"] = category_id
        if offset:
            params["offset"] = offset
        if want_categories and offset == 0:
            params["fieldgroups"] = "MATCHING_ITEMS,CATEGORY_REFINEMENTS"
        resp = _get("/buy/browse/v1/item_summary/search", params, token, marketplace)
        if resp.status_code != 200:
            raise ValueError(f"ebay_browse_search_failed: {resp.status_code} {resp.text[:300]}")
        data = _data(resp)
        page = data.get("itemSummaries") or []
        items.extend(page)
        if want_categories and offset == 0:
            for dist in ((data.get("refinement") or {}).get("categoryDistributions") or []):
                if dist.get("categoryId"):
                    categories.append(str(dist["categoryId"]))
        total = data.get("total")
        offset += PAGE
        if len(page) < PAGE or (isinstance(total, int) and offset >= total):
            break
    return items, categories


def listing_key(summary: dict) -> str | None:
    """One key per eBay listing: variations of the same listing share it."""
    if _is_group(summary):
        group_id = _group_id(summary)
        return f"v1|{group_id}|0" if group_id else None
    return summary.get("itemId")


def _lower_price(a: dict, b: dict) -> dict:
    pa, pb = _dec((a.get("price") or {}).get("value")), _dec((b.get("price") or {}).get("value"))
    if pb is not None and (pa is None or pb < pa):
        return {**a, "price": b.get("price")}
    return a


def fetch_seller_listings(seller: str, marketplace: str = "EBAY_DE", limit: int | None = None) -> dict[str, dict]:
    """
    Every active listing of `seller` (exact username), keyed by itemId.
    Raises ValueError when not even the first search works.
    """
    limit = limit or settings.seller_watch_max_listings
    token = browse._get_app_token()
    wanted = normalize_seller(seller)

    found: dict[str, dict] = {}

    def keep(summaries: list[dict]) -> None:
        for s in summaries:
            if (s.get("seller") or {}).get("username", "").lower() != wanted:
                continue  # eBay ignores the seller filter for a name that is not exact
            key = listing_key(s)
            if not key:
                continue
            if key in found:
                # Search returns one summary per variation (tested live 09.12.2026,
                # tivonix: 14 summaries for 9 listings). Keep one, with the lowest price.
                found[key] = _lower_price(found[key], s)
                continue
            if len(found) < limit:
                found[key] = {**s, "itemId": key}

    first, categories = _search_all_pages(wanted, token, marketplace, limit, q=browse.SELLER_ONLY_QUERY, want_categories=True)
    keep(first)

    for category_id in dict.fromkeys(categories):
        if len(found) >= limit:
            break
        try:
            more, _ = _search_all_pages(wanted, token, marketplace, limit, category_id=category_id)
        except (ValueError, httpx.HTTPError) as exc:
            log.warning("seller watch: category %s of %s failed: %s", category_id, wanted, exc)
            continue
        keep(more)
    return found


def _availability(item: dict) -> tuple[int | None, int | None]:
    av = (item.get("estimatedAvailabilities") or [{}])[0] or {}
    return av.get("estimatedSoldQuantity"), av.get("estimatedAvailableQuantity")


def _is_group(summary: dict) -> bool:
    return bool(summary.get("itemGroupType") or summary.get("itemGroupHref"))


def _group_id(summary: dict) -> str | None:
    if summary.get("legacyItemId"):
        return str(summary["legacyItemId"])
    parts = (summary.get("itemId") or "").split("|")
    return parts[1] if len(parts) >= 2 else None


def _fetch_batch(item_ids: list[str], token: str, marketplace: str) -> dict[str, tuple[int | None, int | None]]:
    try:
        resp = _get("/buy/browse/v1/item/", {"item_ids": ",".join(item_ids), "fieldgroups": "COMPACT"}, token, marketplace)
    except httpx.HTTPError:
        return {}
    if resp.status_code != 200:
        return {}
    return {it.get("itemId"): _availability(it) for it in (_data(resp).get("items") or []) if it.get("itemId")}


def _fetch_single(item_id: str, token: str, marketplace: str) -> tuple[int | None, int | None] | None:
    try:
        resp = _get(f"/buy/browse/v1/item/{item_id}", {"fieldgroups": "COMPACT"}, token, marketplace)
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    return _availability(_data(resp))


def combine_variations(values: list[tuple[int | None, int | None]]) -> tuple[int | None, int | None]:
    """
    Sold/available of a listing with variations from its variations' numbers.
    If every variation reports the same sold number it is taken as the
    listing's own total (counted once); otherwise the variations are added up.
    """
    sold = [s for s, _ in values if s is not None]
    avail = [a for _, a in values if a is not None]
    if not sold:
        total_sold = None
    elif len(sold) > 1 and len(set(sold)) == 1:
        total_sold = sold[0]
    else:
        total_sold = sum(sold)
    return total_sold, (sum(avail) if avail else None)


def _fetch_group(group_id: str, token: str, marketplace: str) -> tuple[int | None, int | None] | None:
    try:
        resp = _get("/buy/browse/v1/item/get_items_by_item_group",
                    {"item_group_id": group_id, "fieldgroups": "COMPACT"}, token, marketplace)
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    items = _data(resp).get("items") or []
    if not items:
        return None
    return combine_variations([_availability(it) for it in items])


def fetch_sold_numbers(summaries: dict[str, dict], marketplace: str = "EBAY_DE") -> dict[str, tuple[int | None, int | None]]:
    """(sold total, available) per itemId. Items eBay did not answer for are missing."""
    token = browse._get_app_token()
    plain = [i for i, s in summaries.items() if not _is_group(s)]
    groups = {i: _group_id(s) for i, s in summaries.items() if _is_group(s)}
    out: dict[str, tuple[int | None, int | None]] = {}

    batches = [plain[n:n + BATCH] for n in range(0, len(plain), BATCH)]
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for result in pool.map(lambda b: _fetch_batch(b, token, marketplace), batches):
            out.update(result)

        # getItems leaves out listings it cannot return; ask for those one by one.
        missing = [i for i in plain if i not in out]
        for item_id, result in zip(missing, pool.map(lambda i: _fetch_single(i, token, marketplace), missing)):
            if result is not None:
                out[item_id] = result

        group_items = [(i, g) for i, g in groups.items() if g]
        for (item_id, _), result in zip(group_items, pool.map(lambda p: _fetch_group(p[1], token, marketplace), group_items)):
            if result is not None:
                out[item_id] = result
    return out


# ---------------------------------------------------------------- storing


def take_snapshot(db: Session, seller: str, day: date | None = None, now: datetime | None = None) -> dict:
    """
    Reads `seller` now and stores it under `day` (default: yesterday, Berlin).
    Does nothing if that day is already stored. Raises ValueError if eBay fails.
    Waits while another seller is being read.
    """
    with _reading:
        return _take_snapshot(db, seller, day, now)


def _take_snapshot(db: Session, seller: str, day: date | None, now: datetime | None) -> dict:
    seller = normalize_seller(seller)
    day = day or label_day(now)
    if db.query(SellerDay).filter(SellerDay.seller == seller, SellerDay.day == day).first():
        return {"seller": seller, "day": day.isoformat(), "status": "skipped"}
    db.commit()  # gives the database connection back while eBay is being read

    global _bytes_read
    _bytes_read = 0
    summaries = fetch_seller_listings(seller)
    numbers = fetch_sold_numbers(summaries) if summaries else {}
    log.info("seller watch read %s: %s listings, %.1f MB from eBay",
             seller, len(summaries), _bytes_read / 1e6)

    previous = (
        db.query(SellerDay)
        .filter(SellerDay.seller == seller, SellerDay.day < day)
        .order_by(SellerDay.day.desc())
        .first()
    )
    known = {row.item_id: row for row in db.query(SellerListing).filter(SellerListing.seller == seller).all()}
    previous_taken_at = previous.taken_at if previous else None

    sold_sum = 0
    revenue = Decimal("0")
    new_listings = 0
    missing_numbers = 0
    for item_id, s in summaries.items():
        sold, available = numbers.get(item_id, (None, None))
        if item_id not in numbers:
            missing_numbers += 1
        price = _dec((s.get("price") or {}).get("value"))
        created = _parse_dt(s.get("itemCreationDate"))
        row = known.get(item_id)

        delta = None
        if previous is not None and sold is not None:
            if row is not None and row.last_sold_total is not None:
                delta = max(0, sold - row.last_sold_total)
            elif created and previous_taken_at and created >= previous_taken_at:
                # Listed after the previous read: everything it sold is new.
                delta = sold
        if row is None:
            if previous is not None:
                new_listings += 1
            row = SellerListing(seller=seller, item_id=item_id, first_seen=day)
            db.add(row)
            known[item_id] = row
        row.title = (s.get("title") or "")[:500]
        row.image_url = ((s.get("image") or {}).get("imageUrl") or "")[:1000] or None
        row.item_web_url = (s.get("itemWebUrl") or "")[:1000] or None
        row.price = price
        row.currency = (s.get("price") or {}).get("currency")
        row.is_variation_group = _is_group(s)
        row.item_creation_date = created
        row.last_seen = day
        if sold is not None:
            row.last_sold_total = sold
        if available is not None:
            row.last_available = available

        db.add(SellerListingDay(
            seller=seller, item_id=item_id, day=day, sold_total=sold, sold_delta=delta,
            price=price, available=available,
        ))
        if delta:
            sold_sum += delta
            if price is not None:
                revenue += price * delta

    ended = 0
    if previous is not None:
        ended = sum(1 for item_id, row in known.items() if item_id not in summaries and row.last_seen == previous.day)

    db.add(SellerDay(
        seller=seller,
        day=day,
        taken_at=(now or berlin_now()).astimezone(timezone.utc),
        is_baseline=previous is None,
        is_partial=bool(previous is not None and previous.is_baseline),
        days_covered=(day - previous.day).days if previous else None,
        listings_count=len(summaries),
        sold=None if previous is None else sold_sum,
        revenue=None if previous is None else revenue.quantize(Decimal("0.01")),
        new_listings=new_listings,
        ended_listings=ended,
        missing_numbers=missing_numbers,
    ))
    db.commit()
    return {
        "seller": seller, "day": day.isoformat(), "status": "baseline" if previous is None else "done",
        "listings": len(summaries), "sold": None if previous is None else sold_sum,
    }


# ---------------------------------------------------------------- single products

ITEM_ID_RE = re.compile(r"/itm/(?:[^/?#]*/)?(\d{9,15})")
PLAIN_ID_RE = re.compile(r"(?<!\d)(\d{9,15})(?!\d)")


def parse_item_id(text_value: str) -> str | None:
    """eBay item number from a link (ebay.de/itm/...), a Browse id (v1|123|0) or the bare number."""
    value = (text_value or "").strip()
    match = ITEM_ID_RE.search(value) or PLAIN_ID_RE.search(value)
    return match.group(1) if match else None


def read_item(legacy_id: str, marketplace: str = "EBAY_DE") -> dict | None:
    """
    Current values of one listing, or None if eBay no longer has it (ended).
    Raises ValueError when eBay cannot be asked right now.
    """
    token = browse._get_app_token()
    resp = _get("/buy/browse/v1/item/get_item_by_legacy_id", {"legacy_item_id": legacy_id}, token, marketplace)
    if resp.status_code == 200:
        it = _data(resp)
        sold, available = _availability(it)
        return {
            "title": it.get("title"), "image_url": (it.get("image") or {}).get("imageUrl"),
            "item_web_url": it.get("itemWebUrl"), "seller": (it.get("seller") or {}).get("username"),
            "price": _dec((it.get("price") or {}).get("value")), "currency": (it.get("price") or {}).get("currency"),
            "sold": sold, "available": available, "is_group": False,
        }
    # A listing with variations is refused here; it has to be read as an item group.
    group = _get("/buy/browse/v1/item/get_items_by_item_group",
                 {"item_group_id": legacy_id, "fieldgroups": "COMPACT"}, token, marketplace)
    items = (_data(group).get("items") or []) if group.status_code == 200 else []
    if items:
        sold, available = combine_variations([_availability(it) for it in items])
        prices = [p for p in (_dec((it.get("price") or {}).get("value")) for it in items) if p is not None]
        first = items[0]
        return {
            "title": first.get("title"), "image_url": (first.get("image") or {}).get("imageUrl"),
            "item_web_url": first.get("itemWebUrl"), "seller": (first.get("seller") or {}).get("username"),
            "price": min(prices) if prices else None, "currency": (first.get("price") or {}).get("currency"),
            "sold": sold, "available": available, "is_group": True,
        }
    if resp.status_code in (400, 404) and group.status_code in (400, 404):
        return None
    raise ValueError(f"ebay_item_failed: {resp.status_code}/{group.status_code} {resp.text[:200]}")


def take_item_snapshot(db: Session, legacy_id: str, day: date | None = None, now: datetime | None = None) -> dict:
    """Reads one listing now and stores it under `day` (default: yesterday, Berlin)."""
    now = now or berlin_now()
    day = day or label_day(now)
    if db.query(TrackedItemDay).filter(TrackedItemDay.legacy_item_id == legacy_id, TrackedItemDay.day == day).first():
        return {"item": legacy_id, "day": day.isoformat(), "status": "skipped"}

    data = read_item(legacy_id)
    tracked = db.query(TrackedItem).filter(TrackedItem.legacy_item_id == legacy_id).first()
    if tracked is None:
        tracked = TrackedItem(legacy_item_id=legacy_id)
        db.add(tracked)
    tracked.last_read_at = now.astimezone(timezone.utc)
    if data is None:
        tracked.ended = True
        db.commit()
        return {"item": legacy_id, "day": day.isoformat(), "status": "ended"}

    previous = (
        db.query(TrackedItemDay)
        .filter(TrackedItemDay.legacy_item_id == legacy_id, TrackedItemDay.day < day)
        .order_by(TrackedItemDay.day.desc())
        .first()
    )
    sold = data["sold"]
    delta = None
    if previous is not None and sold is not None and tracked.last_sold_total is not None:
        delta = max(0, sold - tracked.last_sold_total)

    tracked.ended = False
    tracked.title = (data["title"] or "")[:500]
    tracked.image_url = (data["image_url"] or "")[:1000] or None
    tracked.item_web_url = (data["item_web_url"] or "")[:1000] or None
    tracked.seller = (data["seller"] or "")[:64] or None
    tracked.price = data["price"]
    tracked.currency = data["currency"]
    tracked.is_variation_group = data["is_group"]
    if sold is not None:
        tracked.last_sold_total = sold
    if data["available"] is not None:
        tracked.last_available = data["available"]

    db.add(TrackedItemDay(
        legacy_item_id=legacy_id, day=day, taken_at=now.astimezone(timezone.utc), sold_total=sold, sold_delta=delta,
        price=data["price"], available=data["available"], is_baseline=previous is None,
        days_covered=(day - previous.day).days if previous else None,
    ))
    db.commit()
    return {"item": legacy_id, "day": day.isoformat(), "status": "baseline" if previous is None else "done", "sold": delta}


def start_item_baseline(legacy_id: str) -> None:
    def work():
        try:
            with SessionLocal() as db:
                take_item_snapshot(db, legacy_id)
        except Exception as exc:  # noqa: BLE001 - the nightly loop tries again
            log.warning("item watch baseline %s failed: %s", legacy_id, exc)

    threading.Thread(target=work, daemon=True, name=f"item-watch-{legacy_id}").start()


# ---------------------------------------------------------------- nightly loop

_last_failure: dict[str, float] = {}
_attempts: dict[str, int] = {}  # "kind:key:day" -> tries, so a failing read cannot loop all day


def run_due(now: datetime | None = None) -> list[dict]:
    """Reads every watched seller and product that has no row for last night yet."""
    now = now or berlin_now()
    if now.hour == 0 and now.minute < NIGHT_START_MINUTES:
        return []
    day = label_day(now)
    results = []
    # The lock lives on its own connection for the whole run: a session hands
    # its connection back to the pool on every commit, so taking the lock in
    # one session statement and releasing it in another can leave it stuck on
    # a pooled connection and block every later night.
    lock_conn = engine.connect()
    try:
        got_lock = lock_conn.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": LOCK_ID}).scalar()
        lock_conn.commit()
        if not got_lock:
            return []
        try:
            with SessionLocal() as db:
                sellers = [s for (s,) in db.query(WatchedSeller.seller).distinct().all()]
                done = {s for (s,) in db.query(SellerDay.seller).filter(SellerDay.day == day).all()}
                jobs = [("seller", s, take_snapshot) for s in sellers if s not in done]
                items = [i for (i,) in db.query(WatchedItem.legacy_item_id).distinct().all()]
                items_done = {i for (i,) in db.query(TrackedItemDay.legacy_item_id).filter(TrackedItemDay.day == day).all()}
                ended = {i for (i,) in db.query(TrackedItem.legacy_item_id).filter(TrackedItem.ended.is_(True)).all()}
                jobs += [("item", i, take_item_snapshot) for i in items if i not in items_done and i not in ended]
                db.commit()  # this session gives its connection back while waiting for another read
                for kind, key, job in jobs:
                    if time.time() - _last_failure.get(f"{kind}:{key}", 0) < RETRY_AFTER_FAIL_SECONDS:
                        continue
                    attempt_key = f"{kind}:{key}:{day.isoformat()}"
                    if _attempts.get(attempt_key, 0) >= MAX_ATTEMPTS_PER_DAY:
                        continue
                    _attempts[attempt_key] = _attempts.get(attempt_key, 0) + 1
                    try:
                        results.append(job(db, key, day, now))
                        _last_failure.pop(f"{kind}:{key}", None)
                    except Exception as exc:  # noqa: BLE001 - one seller/item must not stop the others
                        db.rollback()
                        _last_failure[f"{kind}:{key}"] = time.time()
                        log.warning("seller watch: %s %s failed: %s", kind, key, exc)
                        results.append({kind: key, "day": day.isoformat(), "status": "failed"})
        finally:
            lock_conn.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": LOCK_ID})
            lock_conn.commit()
    finally:
        lock_conn.close()
    if results:
        log.info("seller watch: %s", results)
    return results


def start_baseline(seller: str) -> None:
    """First read of a newly watched seller, in the background (takes a while)."""

    def work():
        try:
            with SessionLocal() as db:
                take_snapshot(db, seller)
        except Exception as exc:  # noqa: BLE001 - the nightly loop tries again
            log.warning("seller watch baseline %s failed: %s", seller, exc)

    threading.Thread(target=work, daemon=True, name=f"seller-watch-{seller}").start()


def start() -> None:
    if not settings.seller_watch_enabled:
        return

    def loop():
        time.sleep(60)
        while True:
            try:
                run_due()
            except Exception as exc:  # noqa: BLE001 - try again on the next tick
                log.warning("seller watch loop failed: %s", exc)
            time.sleep(LOOP_SECONDS)

    threading.Thread(target=loop, daemon=True, name="seller-watch").start()
