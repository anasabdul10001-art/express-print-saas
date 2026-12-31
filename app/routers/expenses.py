import base64
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.deps import get_current_user, get_db
from app.models.expense import Expense, ExpenseReceipt
from app.models.user import User
from app.schemas.expense import ExpenseCreate, ExpenseOut, ExpenseSummaryOut, ExpenseUpdate, ReceiptOut
from app.services import (document_crypto, document_files, invoice_ai_service,
                          invoice_archive_service, receipt_scan_service)
from app.services import plan_features

router = APIRouter(prefix="/expenses", tags=["expenses"], dependencies=[Depends(plan_features.require_accounting)])

MAX_RECEIPTS = 5


def _encrypted(content: bytes) -> bytes:
    """Receipts are stored encrypted; without a key nothing new is stored."""
    try:
        return document_crypto.encrypt(content)
    except document_crypto.EncryptionNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@router.get("", response_model=list[ExpenseOut])
def list_expenses(month: str | None = None, category: str | None = None, q: str | None = None,
                  current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    query = db.query(Expense).filter(Expense.tenant_id == current_user.tenant_id)
    span = invoice_archive_service.month_range(month)
    if span:
        query = query.filter(Expense.expense_date >= span[0], Expense.expense_date < span[1])
    if category:
        query = query.filter(Expense.category == category)
    if q:
        like = f"%{q}%"
        query = query.filter(Expense.description.ilike(like) | Expense.supplier.ilike(like)
                             | Expense.invoice_number.ilike(like))
    return query.order_by(Expense.expense_date.desc(), Expense.created_at.desc()).all()


@router.post("/scan")
async def scan_receipt(file: UploadFile = File(...),
                       current_user: User = Depends(get_current_user)):
    """Photo/PDF in, scanned PDF + pre-filled fields out. Books nothing:
    the merchant checks every field, then saves the expense with this PDF."""
    content = await file.read(document_files.MAX_FILE_BYTES + 1)
    kind = document_files.file_type(content)
    fields, read_error = {}, None
    try:
        fields = await run_in_threadpool(invoice_ai_service.read_receipt, content, kind)
    except invoice_ai_service.InvoiceReadError as exc:
        read_error = str(exc)
    if kind == "application/pdf":
        return {"pdf_base64": base64.b64encode(content).decode(), "preview_base64": None,
                "detected": None, "fields": _fields_out(fields), "read_error": read_error}
    try:
        scanned = await run_in_threadpool(receipt_scan_service.scan_photo, content)
    except receipt_scan_service.ScanError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"pdf_base64": base64.b64encode(scanned["pdf"]).decode(),
            "preview_base64": base64.b64encode(scanned["preview_jpeg"]).decode(),
            "detected": scanned["detected"], "fields": _fields_out(fields),
            "read_error": read_error}


def _fields_out(fields: dict) -> dict:
    return {**fields,
            "total": str(fields["total"]) if fields.get("total") is not None else None,
            "vat_amount": str(fields["vat_amount"]) if fields.get("vat_amount") is not None else None}


@router.get("/archive/export.zip")
def export_archive(kind: str = Query("all", pattern="^(all|purchase|sales)$"),
                   month: str | None = None, category: str | None = None, q: str | None = None,
                   current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Einkaufs- und/oder Verkaufsrechnungen as one ZIP for the accountant."""
    try:
        archive = invoice_archive_service.build(db, current_user.tenant_id, kind, month, category, q)
    except invoice_archive_service.TooLarge:
        raise HTTPException(status_code=400, detail="Der Export ist zu groß. Bitte einen Monat wählen.")
    name = {"all": "rechnungsarchiv", "purchase": "einkaufsrechnungen",
            "sales": "verkaufsrechnungen"}[kind]
    return StreamingResponse(archive, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="{name}.zip"'})


@router.get("/summary", response_model=ExpenseSummaryOut)
def expense_summary(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """
    Same UTC-calendar-month boundary used by /orders/summary, so the two
    numbers the frontend combines (gross profit, expenses) always refer to
    the exact same window.
    """
    now = datetime.now(timezone.utc)
    start_of_month = now.replace(day=1).date()

    total = (
        db.query(func.sum(Expense.amount))
        .filter(Expense.tenant_id == current_user.tenant_id, Expense.expense_date >= start_of_month)
        .scalar()
    ) or Decimal("0")

    return ExpenseSummaryOut(expenses_month=total)


@router.post("", response_model=ExpenseOut, status_code=201)
def create_expense(
    payload: ExpenseCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    expense = Expense(tenant_id=current_user.tenant_id, **payload.model_dump())
    db.add(expense)
    db.commit()
    db.refresh(expense)
    return expense


@router.patch("/{expense_id}", response_model=ExpenseOut)
def update_expense(
    expense_id: str,
    payload: ExpenseUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    expense = (
        db.query(Expense)
        .filter(Expense.id == expense_id, Expense.tenant_id == current_user.tenant_id)
        .first()
    )
    if not expense:
        raise HTTPException(status_code=404, detail="Ausgabe nicht gefunden")

    update_data = payload.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(expense, field, value)

    db.commit()
    db.refresh(expense)
    return expense


@router.delete("/{expense_id}", status_code=204)
def delete_expense(
    expense_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    expense = (
        db.query(Expense)
        .filter(Expense.id == expense_id, Expense.tenant_id == current_user.tenant_id)
        .first()
    )
    if not expense:
        raise HTTPException(status_code=404, detail="Ausgabe nicht gefunden")

    db.delete(expense)
    db.commit()


def _receipt(db: Session, tenant_id, expense_id, receipt_id) -> ExpenseReceipt:
    receipt = db.query(ExpenseReceipt).filter(
        ExpenseReceipt.id == receipt_id, ExpenseReceipt.expense_id == expense_id,
        ExpenseReceipt.tenant_id == tenant_id).first()
    if not receipt:
        raise HTTPException(status_code=404, detail="Beleg nicht gefunden")
    return receipt


@router.post("/{expense_id}/receipts", response_model=ReceiptOut, status_code=201)
def add_receipt(
    expense_id: uuid.UUID,
    file: UploadFile = File(...),
    keep_original: bool = Form(False),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # the row lock keeps two uploads at once from passing the limit together
    expense = (db.query(Expense)
               .filter(Expense.id == expense_id, Expense.tenant_id == current_user.tenant_id)
               .with_for_update().first())
    if not expense:
        raise HTTPException(status_code=404, detail="Ausgabe nicht gefunden")
    if db.query(ExpenseReceipt.id).filter(ExpenseReceipt.expense_id == expense_id).count() >= MAX_RECEIPTS:
        raise HTTPException(status_code=400, detail=f"Höchstens {MAX_RECEIPTS} Belege je Ausgabe.")
    content = file.file.read(document_files.MAX_FILE_BYTES + 1)
    kind = document_files.file_type(content)
    name = (file.filename or "beleg")[-255:]
    if kind != "application/pdf":
        # A photo is never stored raw: it is scan-cropped to the receipt and
        # kept as PDF. The original photo only if the merchant asks for it.
        try:
            scanned = receipt_scan_service.scan_photo(content)
        except receipt_scan_service.ScanError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if keep_original:
            db.add(ExpenseReceipt(tenant_id=current_user.tenant_id, expense_id=expense_id,
                                  file_name=("original-" + name)[-255:], content_type=kind,
                                  file_data=_encrypted(content)))
        name = name.rsplit(".", 1)[0] + ".pdf"
        kind, content = "application/pdf", scanned["pdf"]
    receipt = ExpenseReceipt(
        tenant_id=current_user.tenant_id, expense_id=expense_id,
        file_name=name, content_type=kind, file_data=_encrypted(content))
    db.add(receipt)
    db.commit()
    db.refresh(receipt)
    return receipt


@router.get("/{expense_id}/receipts/{receipt_id}")
def download_receipt(
    expense_id: uuid.UUID,
    receipt_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    receipt = _receipt(db, current_user.tenant_id, expense_id, receipt_id)
    try:
        data = document_crypto.decrypt(receipt.file_data)
    except document_crypto.EncryptionNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return document_files.download(receipt.file_name, receipt.content_type, data)


@router.delete("/{expense_id}/receipts/{receipt_id}", status_code=204)
def delete_receipt(
    expense_id: uuid.UUID,
    receipt_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    db.delete(_receipt(db, current_user.tenant_id, expense_id, receipt_id))
    db.commit()
