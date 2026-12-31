"""FCM device-token endpoints for the native NettoDesk app.

The app registers its Firebase token after login (and on token rotation)
and unregisters it on logout. Sending lives in
app/services/fcm_service.py; browser web-push stays in app/routers/push.py.
Registration works before Firebase is configured on the server too — the
response says honestly whether sending is configured yet.
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.models.user import User
from app.services import fcm_service

router = APIRouter(prefix="/push", tags=["push"])


class DeviceTokenIn(BaseModel):
    token: str = Field(min_length=10, max_length=4096)
    platform: str = Field(pattern="^(android|ios)$")
    token_kind: str = Field(default="fid", pattern="^(fid|token)$")
    app_version: str | None = Field(default=None, max_length=20)


class DeviceTokenOut(BaseModel):
    token: str = Field(min_length=10, max_length=4096)


@router.post("/device-token", status_code=201)
def register_device_token(payload: DeviceTokenIn,
                          current_user: User = Depends(get_current_user),
                          db: Session = Depends(get_db)):
    if not payload.token.strip():
        raise HTTPException(status_code=422, detail="token must not be empty")
    row = fcm_service.register_token(
        db, current_user, payload.token.strip(), payload.platform,
        payload.app_version, payload.token_kind)
    return {"id": str(row.id), "registered": True,
            "push_configured": fcm_service.is_configured()}


@router.delete("/device-token")
def unregister_device_token(payload: DeviceTokenOut,
                            current_user: User = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    return {"unregistered": fcm_service.unregister_token(
        db, current_user, payload.token.strip())}
