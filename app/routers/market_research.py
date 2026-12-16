import threading
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.market_research import MarketSnapshot, TrackedSearch
from app.models.user import User
from app.services import plan_features
from app.schemas.market_research import (
    MarketResearchItem,
    MarketSnapshotOut,
    TrackedSearchCreate,
    TrackedSearchOut,
)
from app.services.ebay_browse_service import search_active_listings

router = APIRouter(prefix="/market-research", tags=["market-research"])

# A search keeps about 10 connections to eBay busy and the server is small, so only
# a few run at once and the others wait for their turn. The queue is short: every
# waiting search also occupies one of the 40 threads that serve all other pages.
SEARCHES_AT_ONCE = 3
SEARCHES_IN_LINE = 12
WAIT_SECONDS = 30
BUSY_DETAIL = "Gerade laufen sehr viele Suchen. Bitte in ein paar Sekunden noch einmal versuchen."
_running = threading.BoundedSemaphore(SEARCHES_AT_ONCE)
_admitted = threading.BoundedSemaphore(SEARCHES_AT_ONCE + SEARCHES_IN_LINE)


@router.get("/search", response_model=list[MarketResearchItem])
def search(
    response: Response,
    q: str | None = Query(None, description="Suchbegriff, z.B. Produktname"),
    seller: str | None = Query(None, min_length=1, max_length=64, description="eBay-Verkäufername"),
    created_after: datetime | None = Query(None, description="Nur Angebote, die ab diesem Zeitpunkt eingestellt wurden"),
    limit: int = Query(30, ge=1, le=50),
    offset: int = Query(0, ge=0, le=9950),
    enrich: str | None = Query(None, description="'all' = Verkaufszahlen fuer alle Ergebnisse laden"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Searches eBay's current active listings for `q`. Requires login (any
    tenant), but does NOT require that tenant to have connected their own
    eBay account - this uses an app-level token, not a seller's.
    """
    q = (q or "").strip()
    seller = (seller or "").strip() or None
    if not q and not seller:
        raise HTTPException(status_code=422, detail="Suchbegriff oder Verkäufername angeben")
    if created_after is not None and created_after.tzinfo is None:
        created_after = created_after.replace(tzinfo=timezone.utc)
    # The login check is done. Give the database connection back now, not after eBay
    # has answered: there are only 10, and every other page needs one.
    db.close()
    if not _admitted.acquire(blocking=False):
        raise HTTPException(status_code=503, detail=BUSY_DETAIL)
    try:
        if not _running.acquire(timeout=WAIT_SECONDS):
            raise HTTPException(status_code=503, detail=BUSY_DETAIL)
        try:
            return _search(response, q, seller, created_after, limit, offset, enrich)
        finally:
            _running.release()
    finally:
        _admitted.release()


def _search(response: Response, q: str, seller: str | None, created_after: datetime | None,
            limit: int, offset: int, enrich: str | None) -> list[dict]:
    try:
        stats: dict = {}
        results = search_active_listings(
            q, limit, seller=seller, created_after=created_after, offset=offset,
            enrich_all=(enrich == "all"), stats=stats,
        )
        response.headers["X-Raw-Count"] = str(stats.get("raw_count", len(results)))
        response.headers["X-Window"] = str(stats.get("window", limit))
        return results
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=f"eBay-Suche fehlgeschlagen: {exc}")


@router.post("/tracked", response_model=TrackedSearchOut, status_code=201)
def create_tracked_search(
    payload: TrackedSearchCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    existing = (
        db.query(TrackedSearch)
        .filter(TrackedSearch.tenant_id == current_user.tenant_id, TrackedSearch.query == payload.query)
        .first()
    )
    if existing:
        return existing

    count = db.query(TrackedSearch).filter(TrackedSearch.tenant_id == current_user.tenant_id).count()
    plan_features.check_room(db, current_user.tenant_id, "tracked_search_limit", count, "verfolgte Suchen")

    tracked = TrackedSearch(tenant_id=current_user.tenant_id, query=payload.query)
    db.add(tracked)
    db.commit()
    db.refresh(tracked)
    return tracked


@router.get("/tracked", response_model=list[TrackedSearchOut])
def list_tracked_searches(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return (
        db.query(TrackedSearch)
        .filter(TrackedSearch.tenant_id == current_user.tenant_id)
        .order_by(TrackedSearch.created_at.desc())
        .all()
    )


@router.delete("/tracked/{tracked_id}", status_code=204)
def delete_tracked_search(
    tracked_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tracked = (
        db.query(TrackedSearch)
        .filter(TrackedSearch.id == tracked_id, TrackedSearch.tenant_id == current_user.tenant_id)
        .first()
    )
    if not tracked:
        raise HTTPException(status_code=404, detail="Verfolgter Suchbegriff nicht gefunden")
    db.delete(tracked)
    db.commit()


@router.get("/tracked/{tracked_id}/history", response_model=list[MarketSnapshotOut])
def get_tracked_search_history(
    tracked_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tracked = (
        db.query(TrackedSearch)
        .filter(TrackedSearch.id == tracked_id, TrackedSearch.tenant_id == current_user.tenant_id)
        .first()
    )
    if not tracked:
        raise HTTPException(status_code=404, detail="Verfolgter Suchbegriff nicht gefunden")

    return (
        db.query(MarketSnapshot)
        .filter(MarketSnapshot.tracked_search_id == tracked_id)
        .order_by(MarketSnapshot.snapshot_date.asc())
        .all()
    )
