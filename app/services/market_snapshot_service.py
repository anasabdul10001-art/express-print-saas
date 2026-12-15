"""One data point a day for every tracked search term (models/market_research.py).

Runs in the background loop (background_jobs.py). A term that has no row for
today yet is read, so a restart, a failed read or a term added during the day is
picked up on a later tick without extra bookkeeping.
"""

import logging
import time
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.market_research import MarketSnapshot, TrackedSearch
from app.services.ebay_browse_service import search_active_listings

log = logging.getLogger("market_snapshot")
BERLIN = ZoneInfo("Europe/Berlin")
START_HOUR = 6  # the same time every day, so the points are a day apart
# Fewer than an interactive search: one run covers the terms of every tenant.
SEARCH_LIMIT = 15
RETRY_AFTER_FAIL_SECONDS = 3600

_last_failure: dict = {}


def run_due(db: Session, now: datetime | None = None) -> list[dict]:
    now = (now or datetime.now(BERLIN)).astimezone(BERLIN)
    if now.hour < START_HOUR:
        return []
    today = now.date()
    done = db.query(MarketSnapshot.tracked_search_id).filter(MarketSnapshot.snapshot_date == today)
    due = db.query(TrackedSearch.id, TrackedSearch.query).filter(TrackedSearch.id.notin_(done)).all()
    db.commit()  # no open transaction while eBay answers
    results = []
    for tracked_id, query in due:
        if time.time() - _last_failure.get(tracked_id, 0) < RETRY_AFTER_FAIL_SECONDS:
            continue
        try:
            db.add(_read(tracked_id, query, today))
            db.commit()
            _last_failure.pop(tracked_id, None)
            results.append({"query": query, "status": "saved"})
        except IntegrityError:
            db.rollback()  # stored by another instance, or no longer tracked
        except Exception as exc:  # noqa: BLE001 - one term must not stop the others
            db.rollback()
            _last_failure[tracked_id] = time.time()
            log.warning("market snapshot for %s failed: %r", tracked_id, exc)
            results.append({"query": query, "status": "failed"})
    return results


def _read(tracked_id, query: str, day) -> MarketSnapshot:
    items = search_active_listings(query, limit=SEARCH_LIMIT)
    sold = [i["estimated_sold_quantity"] for i in items if i.get("estimated_sold_quantity") is not None]
    prices = [Decimal(str(i["price"])) for i in items if i.get("price") is not None]
    return MarketSnapshot(
        tracked_search_id=tracked_id, snapshot_date=day, item_count=len(items),
        total_estimated_sold=sum(sold) if sold else None,
        average_price=sum(prices) / len(prices) if prices else None)
