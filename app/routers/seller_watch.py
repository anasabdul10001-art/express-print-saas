"""Seller watch endpoints (see app/services/seller_watch_service.py)."""

import re
import uuid
from datetime import date, timedelta
from urllib.parse import unquote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.core.deps import get_current_user, get_db
from app.models.seller_watch import SellerDay, SellerListing, SellerListingDay, WatchedSeller
from app.models.user import User
from app.services import plan_features
from app.services import ebay_browse_service as browse
from app.services import seller_watch_service as svc

router = APIRouter(prefix="/market-research/sellers", tags=["seller-watch"])

# eBay usernames: letters, digits and . _ - * (no spaces), 2-64 characters.
SELLER_RE = re.compile(r"^[A-Za-z0-9._\-*]{2,64}$")
# Links that already carry the username: the profile page and a "more from this seller" search.
PROFILE_LINK_RE = re.compile(r"/usr/([^/?#\s]+)|[?&]_ssn=([^&#\s]+)", re.IGNORECASE)
STORE_LINK_RE = re.compile(r"/str/", re.IGNORECASE)

NAME_HELP = (
    "Das ist kein eBay-Verkäufername. Der Shop-Name (mit Leerzeichen) ist oft anders als der Verkäufername. "
    "Am einfachsten: den Link zu einem Produkt dieses Händlers einfügen."
)
STORE_LINK_HELP = (
    "Ein Shop-Link (ebay.de/str/…) enthält nicht den Verkäufernamen. "
    "Bitte den Link zu einem Produkt dieses Händlers einfügen."
)


class WatchCreate(BaseModel):
    seller: str = Field(..., min_length=1, max_length=1000, description="eBay username, or a link to one of the seller's listings")


def _resolve_seller(value: str) -> str:
    """
    The username behind what was typed or pasted: a name, a profile link, or a
    link to any listing of the seller. Links are only parsed, never opened; a
    listing's seller is asked from eBay by item number.
    """
    value = value.strip()
    listing = svc.ITEM_ID_RE.search(value)
    if listing:
        try:
            data = svc.read_item(listing.group(1))
        except (ValueError, httpx.HTTPError):
            raise HTTPException(status_code=502, detail="eBay ist gerade nicht erreichbar. Bitte später erneut versuchen.")
        if data is None or not data.get("seller"):
            raise HTTPException(
                status_code=404,
                detail="Dieses Angebot ist bei eBay nicht mehr aktiv. Bitte den Link zu einem anderen Produkt des Händlers einfügen.",
            )
        name = data["seller"]
    elif profile := PROFILE_LINK_RE.search(value):
        name = unquote(profile.group(1) or profile.group(2))
    elif STORE_LINK_RE.search(value):
        raise HTTPException(status_code=422, detail=STORE_LINK_HELP)
    else:
        name = value

    seller = svc.normalize_seller(name)
    if not SELLER_RE.match(seller):
        raise HTTPException(status_code=422, detail=NAME_HELP)
    return seller


def _since(watch: WatchedSeller) -> date:
    """A tenant sees a seller's history from the day before they started watching."""
    created = watch.created_at.astimezone(svc.BERLIN).date() if watch.created_at else svc.berlin_now().date()
    return created - timedelta(days=1)


def _get_watch(db: Session, user: User, watch_id: str) -> WatchedSeller:
    try:
        wid = uuid.UUID(watch_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Händler nicht gefunden")
    watch = db.query(WatchedSeller).filter(WatchedSeller.id == wid, WatchedSeller.tenant_id == user.tenant_id).first()
    if not watch:
        raise HTTPException(status_code=404, detail="Händler nicht gefunden")
    return watch


def _summary(db: Session, watch: WatchedSeller) -> dict:
    since = _since(watch)
    days = (
        db.query(SellerDay)
        .filter(SellerDay.seller == watch.seller, SellerDay.day >= since)
        .order_by(SellerDay.day.desc())
        .limit(31)
        .all()
    )
    last = days[0] if days else None

    def sold_in(n: int) -> int | None:
        if not last:
            return None
        start = last.day - timedelta(days=n - 1)
        values = [d.sold for d in days if d.day >= start and d.sold is not None]
        return sum(values) if values else None

    return {
        "id": str(watch.id),
        "seller": watch.seller,
        "created_at": watch.created_at.isoformat() if watch.created_at else None,
        "last_day": last.day.isoformat() if last else None,
        "taken_at": last.taken_at.isoformat() if last and last.taken_at else None,
        "status": "waiting" if not last else ("baseline" if all(d.is_baseline for d in days) else "ok"),
        "listings_count": last.listings_count if last else None,
        "capped": bool(last and last.listings_count >= settings.seller_watch_max_listings),
        "sold_last_day": last.sold if last else None,
        "revenue_last_day": float(last.revenue) if last and last.revenue is not None else None,
        "sold_7d": sold_in(7),
        "sold_30d": sold_in(30),
    }


def _seller_exists(seller: str) -> bool:
    token = browse._get_app_token()
    resp = svc._get(
        "/buy/browse/v1/item_summary/search",
        {"q": browse.SELLER_ONLY_QUERY, "filter": f"sellers:{{{seller}}}", "limit": 50},
        token, "EBAY_DE",
    )
    if resp.status_code != 200:
        raise ValueError(resp.text[:300])
    return any(
        (s.get("seller") or {}).get("username", "").lower() == seller
        for s in (resp.json().get("itemSummaries") or [])
    )


@router.get("")
def list_watched(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    watches = (
        db.query(WatchedSeller)
        .filter(WatchedSeller.tenant_id == current_user.tenant_id)
        .order_by(WatchedSeller.created_at.desc())
        .all()
    )
    return [_summary(db, w) for w in watches]


@router.post("", status_code=201)
def add_watched(payload: WatchCreate, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    seller = _resolve_seller(payload.seller)

    existing = (
        db.query(WatchedSeller)
        .filter(WatchedSeller.tenant_id == current_user.tenant_id, WatchedSeller.seller == seller)
        .first()
    )
    if existing:
        return _summary(db, existing)

    count = db.query(func.count(WatchedSeller.id)).filter(WatchedSeller.tenant_id == current_user.tenant_id).scalar()
    plan_features.check_room(db, current_user.tenant_id, "seller_watch_limit", count, "Händler")

    try:
        if not _seller_exists(seller):
            raise HTTPException(
                status_code=404,
                detail="Kein eBay-Verkäufer mit diesem Namen und aktiven Angeboten gefunden. "
                       "Tipp: den Link zu einem Produkt dieses Händlers einfügen.",
            )
    except (ValueError, httpx.HTTPError):
        raise HTTPException(status_code=502, detail="eBay ist gerade nicht erreichbar. Bitte später erneut versuchen.")

    watch = WatchedSeller(tenant_id=current_user.tenant_id, seller=seller)
    db.add(watch)
    db.commit()
    db.refresh(watch)

    already_read = db.query(SellerDay.id).filter(SellerDay.seller == seller).first()
    if not already_read:
        svc.start_baseline(seller)
    return _summary(db, watch)


@router.delete("/{watch_id}", status_code=204)
def remove_watched(watch_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    watch = _get_watch(db, current_user, watch_id)
    seller = watch.seller
    db.delete(watch)
    db.commit()
    # Nobody watches this seller any more: drop the stored data too.
    if not db.query(WatchedSeller.id).filter(WatchedSeller.seller == seller).first():
        db.query(SellerListingDay).filter(SellerListingDay.seller == seller).delete(synchronize_session=False)
        db.query(SellerListing).filter(SellerListing.seller == seller).delete(synchronize_session=False)
        db.query(SellerDay).filter(SellerDay.seller == seller).delete(synchronize_session=False)
        db.commit()


@router.get("/{watch_id}/days")
def seller_days(
    watch_id: str,
    limit: int = Query(90, ge=1, le=366),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    watch = _get_watch(db, current_user, watch_id)
    rows = (
        db.query(SellerDay)
        .filter(SellerDay.seller == watch.seller, SellerDay.day >= _since(watch))
        .order_by(SellerDay.day.desc())
        .limit(limit)
        .all()
    )
    return [
        {
            "day": r.day.isoformat(),
            "taken_at": r.taken_at.isoformat() if r.taken_at else None,
            "is_baseline": r.is_baseline,
            "is_partial": r.is_partial,
            "days_covered": r.days_covered,
            "listings_count": r.listings_count,
            "sold": r.sold,
            "revenue": float(r.revenue) if r.revenue is not None else None,
            "new_listings": r.new_listings,
            "ended_listings": r.ended_listings,
            "missing_numbers": r.missing_numbers,
        }
        for r in rows
    ]


@router.get("/{watch_id}/listings")
def seller_listings(
    watch_id: str,
    period: int = Query(1, ge=0, le=366, description="Verkäufe der letzten N Tage (0 = seit Beobachtungsbeginn)"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    watch = _get_watch(db, current_user, watch_id)
    since = _since(watch)
    last = (
        db.query(SellerDay)
        .filter(SellerDay.seller == watch.seller, SellerDay.day >= since)
        .order_by(SellerDay.day.desc())
        .first()
    )
    if not last:
        return {"last_day": None, "period": period, "items": []}

    start = since if period == 0 else max(since, last.day - timedelta(days=period - 1))
    sold_rows = (
        db.query(SellerListingDay.item_id, func.sum(SellerListingDay.sold_delta))
        .filter(SellerListingDay.seller == watch.seller, SellerListingDay.day >= start, SellerListingDay.day <= last.day)
        .group_by(SellerListingDay.item_id)
        .all()
    )
    sold_by_item = {item_id: (int(total) if total is not None else None) for item_id, total in sold_rows}

    listings = (
        db.query(SellerListing)
        .filter(SellerListing.seller == watch.seller, SellerListing.last_seen >= since)
        .all()
    )
    items = []
    for row in listings:
        items.append({
            "id": str(row.id),
            "item_id": row.item_id,
            "title": row.title,
            "image_url": row.image_url,
            "item_web_url": row.item_web_url,
            "price": float(row.price) if row.price is not None else None,
            "currency": row.currency,
            "sold_period": sold_by_item.get(row.item_id),
            "sold_total": row.last_sold_total,
            "available": row.last_available,
            "first_seen": row.first_seen.isoformat(),
            "last_seen": row.last_seen.isoformat(),
            "active": row.last_seen == last.day,
            "is_new": row.first_seen >= start and row.first_seen > since,
            "is_variation_group": row.is_variation_group,
        })
    items.sort(key=lambda i: (i["sold_period"] or 0, i["sold_total"] or 0), reverse=True)
    return {"last_day": last.day.isoformat(), "period": period, "from": start.isoformat(), "items": items}


@router.get("/{watch_id}/listings/{listing_id}/days")
def listing_days(
    watch_id: str,
    listing_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    watch = _get_watch(db, current_user, watch_id)
    try:
        lid = uuid.UUID(listing_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Artikel nicht gefunden")
    listing = db.query(SellerListing).filter(SellerListing.id == lid, SellerListing.seller == watch.seller).first()
    if not listing:
        raise HTTPException(status_code=404, detail="Artikel nicht gefunden")
    rows = (
        db.query(SellerListingDay)
        .filter(
            SellerListingDay.seller == watch.seller,
            SellerListingDay.item_id == listing.item_id,
            SellerListingDay.day >= _since(watch),
        )
        .order_by(SellerListingDay.day.desc())
        .limit(366)
        .all()
    )
    return [
        {
            "day": r.day.isoformat(),
            "sold_total": r.sold_total,
            "sold": r.sold_delta,
            "price": float(r.price) if r.price is not None else None,
            "available": r.available,
        }
        for r in rows
    ]
