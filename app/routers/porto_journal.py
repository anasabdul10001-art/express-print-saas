"""Deutsche Post Portokasse: import the Buchungsjournal CSV and show it as a business or private report."""

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db
from app.core.rate_limit import limiter
from app.models.porto_journal import PortoJournalEntry
from app.models.tenant import Tenant
from app.models.user import User
from app.services import porto_journal_export as exporter
from app.services import porto_journal_service as journal

router = APIRouter(prefix="/portokasse", tags=["portokasse"])

MAX_FILE_BYTES = 2 * 1024 * 1024
Mode = Literal["gewerbe", "privat"]


class ModeIn(BaseModel):
    mode: Mode


def _tenant(db: Session, user: User) -> Tenant:
    return db.get(Tenant, user.tenant_id)


@router.get("/settings")
def get_mode(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return {"mode": _tenant(db, current_user).porto_report_mode}


@router.put("/settings")
def set_mode(payload: ModeIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    tenant = _tenant(db, current_user)
    tenant.porto_report_mode = payload.mode
    db.commit()
    return {"mode": tenant.porto_report_mode}


@router.post("/import")
@limiter.limit("20/minute")
async def import_journal(request: Request, file: UploadFile, current_user: User = Depends(get_current_user),
                         db: Session = Depends(get_db)):
    content = await file.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="Datei zu groß (max. 2 MB).")
    try:
        return journal.import_file(db, current_user.tenant_id, content)
    except journal.JournalError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


def _report(db: Session, user: User, mode: str | None, month: str | None, start: date | None,
            end: date | None) -> dict:
    try:
        first, last = journal.period(month, start, end)
    except journal.JournalError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return journal.report(db, user.tenant_id, mode or _tenant(db, user).porto_report_mode, first, last)


@router.get("/report")
def report(
    mode: Mode | None = None,
    month: str | None = Query(None, description="JJJJ-MM"),
    start: date | None = None,
    end: date | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """mode empty = the one saved in the settings."""
    result = _report(db, current_user, mode, month, start, end)
    result["months"] = journal.months(db, current_user.tenant_id)
    return result


FORMATS = {
    "csv": ("text/csv; charset=utf-8", exporter.to_csv),
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", exporter.to_xlsx),
    "pdf": ("application/pdf", exporter.to_pdf),
}


@router.get("/export.{fmt}")
@limiter.limit("20/minute")
def export(
    request: Request,
    fmt: Literal["csv", "xlsx", "pdf"],
    mode: Mode | None = None,
    month: str | None = None,
    start: date | None = None,
    end: date | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    data = _report(db, current_user, mode, month, start, end)
    media_type, build = FORMATS[fmt]
    span = month or "-".join(p for p in (data["start"], data["end"]) if p) or "alle"
    name = f"portokasse-{'portokosten' if data['mode'] == 'gewerbe' else 'uebersicht'}-{span}.{fmt}"
    return Response(content=build(data), media_type=media_type,
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.delete("/entries", status_code=204)
def delete_all(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Removes every imported Portokasse row (only this list; nothing at Deutsche Post)."""
    db.query(PortoJournalEntry).filter(PortoJournalEntry.tenant_id == current_user.tenant_id).delete()
    db.commit()
