"""Push subscription endpoints for the installable NettoDesk app (PWA).

The browser asks for the VAPID public key, subscribes with the push service,
and stores the subscription here. Permission is only ever requested from the
user pressing the enable button in the app (frontend/app/pwa.js).
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.user import User
from app.services import push_service

router = APIRouter(prefix="/push", tags=["push"])


class SubscribeIn(BaseModel):
    endpoint: str = Field(min_length=10, max_length=2000)
    p256dh: str = Field(min_length=10, max_length=255)
    auth: str = Field(min_length=5, max_length=255)


class UnsubscribeIn(BaseModel):
    endpoint: str = Field(min_length=10, max_length=2000)


@router.get("/vapid-public-key")
def vapid_public_key(current_user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    return {"public_key": push_service.public_key(db)}


@router.post("/subscribe", status_code=201)
def subscribe(payload: SubscribeIn, request: Request,
              current_user: User = Depends(get_current_user),
              db: Session = Depends(get_db)):
    if not payload.endpoint.startswith("https://"):
        raise HTTPException(status_code=422, detail="endpoint must be https")
    row = push_service.subscribe(db, current_user, payload.endpoint, payload.p256dh,
                                 payload.auth, request.headers.get("user-agent"))
    return {"id": str(row.id), "subscribed": True}


@router.delete("/subscribe")
def unsubscribe(payload: UnsubscribeIn,
                current_user: User = Depends(get_current_user),
                db: Session = Depends(get_db)):
    return {"unsubscribed": push_service.unsubscribe(db, current_user, payload.endpoint)}


@router.post("/test")
def send_test(current_user: User = Depends(get_current_user),
              db: Session = Depends(get_db)):
    sent = push_service.notify_tenant(
        db, current_user.tenant_id, "NettoDesk",
        "Benachrichtigungen sind aktiv. Neue Bestellungen, Kundennachrichten und "
        "Druckfehler melden sich hier.", "/app/dashboard.html", "test")
    return {"sent": sent}
