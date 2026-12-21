import json
import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, joinedload

from app.core.deps import get_current_user, get_db, get_print_agent_from_api_key
from app.models.dhl_account import DhlAccount
from app.models.order import Order, OrderItem
from app.models.print_agent import PrintAgent
from app.models.print_job import PrintJob
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.print_job import PrintJobStatusUpdate, TestPrintJobCreate
from app.services import browser_print_service, dhl_service, label_paper_service, label_price_service, plan_limit, stamp_ship_service
from app.services.dhl_service import DhlShipmentError

router = APIRouter(prefix="/print-jobs", tags=["print-jobs"])
log = logging.getLogger("print_jobs")


def _resolve_package(order: Order, tenant: Tenant) -> tuple[Decimal, int, int, int]:
    """
    MVP simplification (same spirit as the single-agent routing below):
    doesn't do real bin-packing for a multi-box order. Weight is only taken
    from the order's own items if EVERY item has a known weight - a partial
    sum would silently understate the real weight, which is worse than
    falling back to the tenant's default. Dimensions come from the first
    item that has its own set, or the tenant default otherwise.
    """
    total_weight = Decimal("0")
    all_weights_known = True
    dims: tuple[int, int, int] | None = None

    for item in order.items:
        product = item.product
        if product and product.weight_kg:
            total_weight += product.weight_kg * item.quantity
        else:
            all_weights_known = False
        if dims is None and product and product.length_cm and product.width_cm and product.height_cm:
            dims = (product.length_cm, product.width_cm, product.height_cm)

    if not all_weights_known or total_weight <= 0:
        total_weight = tenant.default_package_weight_kg
    if dims is None:
        dims = (tenant.default_package_length_cm, tenant.default_package_width_cm, tenant.default_package_height_cm)

    return (total_weight, *dims)


@router.post("/test", status_code=status.HTTP_201_CREATED)
def create_test_job(
    payload: TestPrintJobCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Manually enqueues a print job for a specific agent, without needing a
    real order. This is what lets you test end-to-end printing before the
    Orders module (Module A) exists. Point label_pdf_url at any publicly
    reachable PDF for now.
    """
    agent = (
        db.query(PrintAgent)
        .filter(PrintAgent.id == payload.print_agent_id, PrintAgent.tenant_id == current_user.tenant_id)
        .first()
    )
    if not agent:
        raise HTTPException(status_code=404, detail="Print agent not found for this account")

    job = PrintJob(
        tenant_id=current_user.tenant_id,
        print_agent_id=agent.id,
        label_pdf_url=str(payload.label_pdf_url),
        rotation_degrees=payload.rotation_degrees,
        label_format=payload.label_format,
        status="pending",
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    return {"id": str(job.id), "status": job.status}


@router.post("/order/{order_id}", status_code=status.HTTP_201_CREATED)
def trigger_print_for_order(
    order_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    The "Print Label" button. Also usable in INSTANT mode (e.g. a reprint).
    """
    order = (
        db.query(Order)
        .options(joinedload(Order.items).joinedload(OrderItem.product))
        .filter(Order.id == order_id, Order.tenant_id == current_user.tenant_id)
        .first()
    )
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    plan_limit.ensure_can_print(db, current_user.tenant_id, order.id)  # before a DHL label is paid for

    tenant = db.query(Tenant).filter(Tenant.id == current_user.tenant_id).first()

    # MVP simplification: assign to the tenant's most-recently-active agent.
    # Once multi-printer/multi-warehouse routing matters (Business tier),
    # this needs a real rule - e.g. "route by store_settings" or "let the
    # user pick a target agent per order."
    agent = (
        db.query(PrintAgent)
        .filter(PrintAgent.tenant_id == current_user.tenant_id, PrintAgent.status != "disabled")
        .order_by(PrintAgent.last_seen_at.desc().nullslast())
        .first()
    )
    if not agent:
        raise HTTPException(status_code=400, detail="No active print agent found for this account")

    # All print modes queue a shipping-label job here. If this tenant has connected their own DHL account, buy a
    # real label from DHL now; otherwise fall back to the placeholder URL,
    # same as before this integration existed - connecting DHL is optional,
    # and everyone who hasn't shouldn't lose the ability to print at all.
    connected = (
        db.query(DhlAccount)
        .filter(DhlAccount.tenant_id == current_user.tenant_id, DhlAccount.status == "CONNECTED")
        .first()
    )
    # A test (sandbox) connection never touches an order: it would send the buyer's
    # data to DHL's test system and print a label that cannot be shipped.
    dhl_account = connected if connected and connected.environment == "PRODUCTION" else None

    job_id = uuid.uuid4()
    label_pdf_url = None
    label_pdf_data = None
    rotation = 90

    if not dhl_account:
        # No DHL contract: the only real label is one the seller uploaded for
        # this order (eBay/Packlink/DHL PDF). Reprints reuse it. Without one
        # we refuse instead of queueing a fake job that prints nothing.
        previous = (
            db.query(PrintJob)
            .filter(PrintJob.order_id == order.id, PrintJob.label_pdf_data.isnot(None))
            .order_by(PrintJob.created_at.desc())
            .first()
        )
        if not previous:
            raise HTTPException(
                status_code=400,
                detail="Kein Versandetikett vorhanden: Lade das Etikett-PDF (eBay/Packlink/DHL) "
                       "für diese Bestellung hoch " + (
                           "- DHL ist nur im Testmodus verbunden und wird nicht für Bestellungen verwendet."
                           if connected else "oder verbinde ein DHL-Konto."),
            )
        label_pdf_data = previous.label_pdf_data
        rotation = previous.rotation_degrees
        label_pdf_url = f"{str(request.base_url).rstrip('/')}/print-jobs/{job_id}/label"

    if dhl_account:
        if not order.recipient_street1 or not order.recipient_city or not order.recipient_zip:
            raise HTTPException(
                status_code=400,
                detail="Für diese Bestellung fehlt eine vollständige Lieferadresse - "
                       "DHL-Versandetikett kann nicht erstellt werden.",
            )

        tenant_row = db.query(Tenant).filter(Tenant.id == current_user.tenant_id).first()
        weight_kg, length_cm, width_cm, height_cm = _resolve_package(order, tenant_row)
        try:
            result = dhl_service.create_shipment_label(dhl_account, order, weight_kg, length_cm, width_cm, height_cm)
        except DhlShipmentError as exc:
            raise HTTPException(status_code=502, detail=str(exc))

        try:
            label_pdf_data, rotation = label_paper_service.fit_label(result.label_pdf, tenant.label_paper)
        except Exception:  # noqa: BLE001 - the label is paid for: print it unfitted rather than lose it
            log.warning("could not fit the DHL label for job %s", job_id, exc_info=True)
            label_pdf_data = result.label_pdf
        label_pdf_url = f"{str(request.base_url).rstrip('/')}/print-jobs/{job_id}/label"
        order.tracking_number = result.tracking_number
        label_price_service.book(order, label_price_service.dhl_price(tenant, weight_kg))

    job = PrintJob(
        id=job_id,
        tenant_id=current_user.tenant_id,
        print_agent_id=agent.id,
        order_id=order.id,
        label_pdf_url=label_pdf_url,
        label_pdf_data=label_pdf_data,
        rotation_degrees=rotation,
        label_format="4x6",
        status="pending",
    )
    db.add(job)
    order.status = "ready_to_print"
    db.commit()
    db.refresh(job)

    return {"id": str(job.id), "status": job.status, "order_id": str(order.id)}


@router.post("/order/{order_id}/upload-label", status_code=status.HTTP_201_CREATED)
async def upload_label_for_order(
    order_id: str,
    request: Request,
    file: UploadFile = File(...),
    tracking_number: str | None = Form(None),
    label_cost: Decimal | None = Form(None, ge=0, le=1000, decimal_places=2),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Attaches a ready-made shipping label PDF to an order and queues it for
    the print agent. This is the real label path for sellers without their own
    DHL contract (label bought on eBay, Packlink, DHL website...)."""
    order = db.query(Order).filter(Order.id == order_id, Order.tenant_id == current_user.tenant_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    plan_limit.ensure_can_print(db, current_user.tenant_id, order.id)
    data = await file.read()
    if not data.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="Bitte eine PDF-Datei hochladen.")
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Datei zu groß (max. 5 MB).")

    agent = (
        db.query(PrintAgent)
        .filter(PrintAgent.tenant_id == current_user.tenant_id, PrintAgent.status != "disabled")
        .order_by(PrintAgent.last_seen_at.desc().nullslast())
        .first()
    )
    if not agent:
        raise HTTPException(status_code=400, detail="No active print agent found for this account")

    job_id = uuid.uuid4()
    db.add(PrintJob(
        id=job_id, tenant_id=current_user.tenant_id, print_agent_id=agent.id, order_id=order.id,
        label_pdf_url=f"{str(request.base_url).rstrip('/')}/print-jobs/{job_id}/label",
        label_pdf_data=data, rotation_degrees=90, label_format="4x6", status="pending",
    ))
    if tracking_number and tracking_number.strip():
        order.tracking_number = tracking_number.strip()
    label_price_service.book(order, label_cost)
    order.status = "ready_to_print"
    db.commit()
    return {"id": str(job_id), "status": "pending", "order_id": str(order.id)}


class BrowserBatchPrint(BaseModel):
    order_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)
    paper: str = "original"
    format: str = "pdf"


def _browser_paper(paper: str) -> str:
    if paper not in browser_print_service.PAPERS:
        raise HTTPException(status_code=422, detail="Unbekannte Papiergröße.")
    return paper


@router.get("/browser/order/{order_id}")
def browser_print_order(
    order_id: uuid.UUID,
    paper: str = Query("original"),
    format: str = Query("pdf"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The order's existing label as an inline PDF for the browser print
    dialog. Reads only: no postage is bought and the order is untouched."""
    _browser_paper(paper)
    order = db.query(Order).filter(
        Order.id == order_id, Order.tenant_id == current_user.tenant_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    try:
        pdf = browser_print_service.fit(
            browser_print_service.label_for_order(db, current_user.tenant_id, order), paper)
    except browser_print_service.NoLabel as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ValueError:
        raise HTTPException(status_code=400, detail="Das Etikett-PDF enthält nichts zum Drucken.")
    if format == "png":
        return browser_print_service.png_payload(pdf)
    return Response(content=pdf, media_type="application/pdf", headers={
        "Content-Disposition": 'inline; filename="etikett.pdf"', "Cache-Control": "no-store"})


@router.post("/browser/batch")
def browser_print_batch(
    payload: BrowserBatchPrint,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Selected orders' existing labels as one PDF, a page per label. Orders
    without a label (or not this tenant's) are skipped and counted in the
    X-Labels-Skipped header so the page can tell the seller."""
    _browser_paper(payload.paper)
    orders = {o.id: o for o in db.query(Order).filter(
        Order.id.in_(payload.order_ids), Order.tenant_id == current_user.tenant_id).all()}
    pdfs, skipped = [], 0
    for order_id in payload.order_ids:
        order = orders.get(order_id)
        if order is None:
            skipped += 1
            continue
        try:
            pdfs.append(browser_print_service.fit(
                browser_print_service.label_for_order(db, current_user.tenant_id, order),
                payload.paper))
        except (browser_print_service.NoLabel, ValueError):
            skipped += 1
    if not pdfs:
        raise HTTPException(
            status_code=400,
            detail=f"Keine der {len(payload.order_ids)} Bestellungen hat ein Etikett zum Drucken.")
    merged = browser_print_service.merge(pdfs)
    if payload.format == "png":
        return Response(
            content=json.dumps(
                browser_print_service.png_payload(merged)),
            media_type="application/json",
            headers={"Cache-Control": "no-store",
                     "X-Labels-Printed": str(len(pdfs)),
                     "X-Labels-Skipped": str(skipped)})
    return Response(content=merged,
                    media_type="application/pdf", headers={
                        "Content-Disposition": 'inline; filename="etiketten.pdf"',
                        "Cache-Control": "no-store",
                        "X-Labels-Printed": str(len(pdfs)),
                        "X-Labels-Skipped": str(skipped)})


@router.get("/{job_id}/label")
def get_print_job_label(job_id: str, db: Session = Depends(get_db)):
    """
    Serves a DHL-generated label's raw PDF bytes. Deliberately unauthenticated:
    the Print Agent's downloader (print-agent/agent_core.py) does a plain
    `requests.get(job["label_pdf_url"])` with no Authorization header, and a
    print job's id is an unguessable UUID that's never exposed publicly -
    only to the tenant's own authenticated dashboard and their own print
    agent (which learns it from the equally-authenticated next-job poll) -
    so knowing it is treated as sufficient to fetch the one label it points to.
    """
    job = db.query(PrintJob).filter(PrintJob.id == job_id).first()
    if not job or not job.label_pdf_data:
        raise HTTPException(status_code=404, detail="Label not found")
    data = job.label_pdf_data
    if job.label_fetched_at is None:
        job.label_fetched_at = datetime.now(timezone.utc)  # from now on it may be on paper: never given out again
        db.commit()
    # Only the label or stamp itself: the packing slip was removed on purpose.
    return Response(content=data, media_type="application/pdf")


@router.patch("/{job_id}/status")
def update_job_status(
    job_id: str,
    payload: PrintJobStatusUpdate,
    background: BackgroundTasks,
    agent: PrintAgent = Depends(get_print_agent_from_api_key),
    db: Session = Depends(get_db),
):
    """Called by the Print Agent to report a job as printed or failed."""
    job = db.query(PrintJob).filter(PrintJob.id == job_id, PrintJob.print_agent_id == agent.id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Print job not found for this agent")

    if payload.status not in ("printed", "failed"):
        raise HTTPException(status_code=400, detail="status must be 'printed' or 'failed'")

    job.status = payload.status
    job.error_message = payload.error_message
    if payload.status == "printed" and job.order_id:
        # Printed orders leave the "not printed" list. Shipped, cancelled and similar ones stay as they are.
        order = db.get(Order, job.order_id)
        if order and order.status in ("new", "ready_to_print"):
            order.status = "printed"
    db.commit()
    if payload.status == "failed":
        from app.services import push_service
        push_service.notify_print_failed(db, job.tenant_id)
    if payload.status == "printed" and job.order_id:
        # After the answer: reporting to eBay can take seconds, and the print program waits only a few.
        background.add_task(stamp_ship_service.ship_printed_order, job.order_id)

    return {"id": str(job.id), "status": job.status}
