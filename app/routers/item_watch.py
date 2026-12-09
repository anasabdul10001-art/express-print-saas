"""Product watch: single eBay listings a tenant follows (see seller_watch_service)."""

import uuid
from datetime import timedelta

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.core.deps import get_current_user, get_db
from app.models.seller_watch import TrackedItem, TrackedItemDay, WatchedItem
from app.models.user import User
from app.services import seller_watch_service as svc

router = APIRouter(prefix="/market-research/items", tags=["item-watch"])


class ItemWatchCreate(BaseModel):
    item: str = Field(..., min_length=1, max_length=1000, description="eBay link or item number")


def _since(watch: WatchedItem):
    created = watch.created_at.astimezone(svc.BERLIN).date() if watch.created_at else svc.berlin_now().date()
    return created - timedelta(days=1)


def _get_watch(db: Session, user: User, watch_id: str) -> WatchedItem:
    try:
        wid = uuid.UUID(watch_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Produkt nicht gefunden")
    watch = db.query(WatchedItem).filter(WatchedItem.id == wid, WatchedItem.tenant_id == user.tenant_id).first()
    if not watch:
        raise HTTPException(status_code=404, detail="Produkt nicht gefunden")
    return watch


def _summary(db: Session, watch: WatchedItem) -> dict:
    tracked = db.query(TrackedItem).filter(TrackedItem.legacy_item_id == watch.legacy_item_id).first()
    days = (
        db.query(TrackedItemDay)
        .filter(TrackedItemDay.legacy_item_id == watch.legacy_item_id, TrackedItemDay.day >= _since(watch))
        .order_by(TrackedItemDay.day.desc())
        .limit(31)
        .all()
    )
    last = days[0] if days else None

    def sold_in(n: int):
        if not last:
            return None
        start = last.day - timedelta(days=n - 1)
        values = [d.sold_delta for d in days if d.day >= start and d.sold_delta is not None]
        return sum(values) if values else None

    if tracked and tracked.ended:
        status = "ended"
    elif not last:
        status = "waiting"
    elif all(d.is_baseline for d in days):
        status = "baseline"
    else:
        status = "ok"
    return {
        "id": str(watch.id),
        "item_id": watch.legacy_item_id,
        "created_at": watch.created_at.isoformat() if watch.created_at else None,
        "title": tracked.title if tracked else None,
        "image_url": tracked.image_url if tracked else None,
        "item_web_url": (tracked.item_web_url if tracked and tracked.item_web_url else f"https://www.ebay.de/itm/{watch.legacy_item_id}"),
        "seller": tracked.seller if tracked else None,
        "price": float(tracked.price) if tracked and tracked.price is not None else None,
        "currency": tracked.currency if tracked else None,
        "is_variation_group": bool(tracked and tracked.is_variation_group),
        "sold_total": tracked.last_sold_total if tracked else None,
        "available": tracked.last_available if tracked else None,
        "status": status,
        "last_day": last.day.isoformat() if last else None,
        "taken_at": last.taken_at.isoformat() if last and last.taken_at else None,
        "sold_last_day": last.sold_delta if last else None,
        "sold_7d": sold_in(7),
        "sold_30d": sold_in(30),
    }


@router.get("")
def list_items(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    watches = (
        db.query(WatchedItem)
        .filter(WatchedItem.tenant_id == current_user.tenant_id)
        .order_by(WatchedItem.created_at.desc())
        .all()
    )
    return [_summary(db, w) for w in watches]


@router.post("", status_code=201)
def add_item(payload: ItemWatchCreate, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    legacy_id = svc.parse_item_id(payload.item)
    if not legacy_id:
        raise HTTPException(status_code=422, detail="Bitte einen eBay-Link oder eine Artikelnummer eingeben.")

    existing = (
        db.query(WatchedItem)
        .filter(WatchedItem.tenant_id == current_user.tenant_id, WatchedItem.legacy_item_id == legacy_id)
        .first()
    )
    if existing:
        return _summary(db, existing)

    count = db.query(func.count(WatchedItem.id)).filter(WatchedItem.tenant_id == current_user.tenant_id).scalar()
    if count >= settings.item_watch_max_per_tenant:
        raise HTTPException(
            status_code=409,
            detail=f"Höchstens {settings.item_watch_max_per_tenant} Produkte gleichzeitig. Bitte zuerst eines entfernen.",
        )

    known = db.query(TrackedItem).filter(TrackedItem.legacy_item_id == legacy_id).first()
    if not known or known.ended:
        try:
            data = svc.read_item(legacy_id)
        except (ValueError, httpx.HTTPError):
            raise HTTPException(status_code=502, detail="eBay ist gerade nicht erreichbar. Bitte später erneut versuchen.")
        if data is None:
            raise HTTPException(status_code=404, detail="Kein aktives eBay-Angebot mit dieser Nummer gefunden.")

    watch = WatchedItem(tenant_id=current_user.tenant_id, legacy_item_id=legacy_id)
    db.add(watch)
    db.commit()
    db.refresh(watch)
    if not db.query(TrackedItemDay.id).filter(TrackedItemDay.legacy_item_id == legacy_id).first():
        svc.start_item_baseline(legacy_id)
    return _summary(db, watch)


@router.delete("/{watch_id}", status_code=204)
def remove_item(watch_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    watch = _get_watch(db, current_user, watch_id)
    legacy_id = watch.legacy_item_id
    db.delete(watch)
    db.commit()
    # Nobody follows this listing any more: drop the stored data too.
    if not db.query(WatchedItem.id).filter(WatchedItem.legacy_item_id == legacy_id).first():
        db.query(TrackedItemDay).filter(TrackedItemDay.legacy_item_id == legacy_id).delete(synchronize_session=False)
        db.query(TrackedItem).filter(TrackedItem.legacy_item_id == legacy_id).delete(synchronize_session=False)
        db.commit()


@router.get("/{watch_id}/days")
def item_days(
    watch_id: str,
    limit: int = Query(90, ge=1, le=366),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    watch = _get_watch(db, current_user, watch_id)
    rows = (
        db.query(TrackedItemDay)
        .filter(TrackedItemDay.legacy_item_id == watch.legacy_item_id, TrackedItemDay.day >= _since(watch))
        .order_by(TrackedItemDay.day.desc())
        .limit(limit)
        .all()
    )
    return [
        {
            "day": r.day.isoformat(),
            "taken_at": r.taken_at.isoformat() if r.taken_at else None,
            "is_baseline": r.is_baseline,
            "days_covered": r.days_covered,
            "sold_total": r.sold_total,
            "sold": r.sold_delta,
            "price": float(r.price) if r.price is not None else None,
            "available": r.available,
        }
        for r in rows
    ]
