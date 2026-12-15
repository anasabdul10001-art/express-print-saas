import base64
import logging
import time
import uuid
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.crypto import decrypt_token, encrypt_token
from app.core.deps import get_current_user, get_db
from app.core.rate_limit import limiter
from app.config import settings
from app.models.internetmarke import (BLOCKING_STATES, InternetmarkeAccount, InternetmarkePurchase,
                                       ProductPostageTier)
from app.models.order import Order, OrderItem
from app.models.product import Product
from app.models.print_agent import PrintAgent
from app.models.print_job import PrintJob
from app.services import agent_idle_cache
from app.models.user import User
from app.schemas.internetmarke import (InternetmarkeBuy, InternetmarkeChoice, InternetmarkeConnect,
                                       InternetmarkeOwnAddress, InternetmarkePageFormat, InternetmarkePrintMode,
                                       InternetmarkePrintSettings, InternetmarkeSendStampNumber, PostageTiers, PostageWeight, DefaultPostage)
from app.services import internetmarke_products, internetmarke_service, label_paper_service, order_money, plan_limit, postage_auto, stamp_ship_service
from app.services.dhl_service import _to_alpha3
from app.services.internetmarke_service import (ADDRESS_ZONE, FRANKING_ZONE, InternetmarkeError,
                                                InternetmarkeOutcomeUnknown)

router = APIRouter(prefix="/internetmarke", tags=["internetmarke"])
log = logging.getLogger("internetmarke")

TERMS_REQUIRED = "Bitte bestätige zuerst die AGB INTERNETMARKE der Deutschen Post."
# After this long a PENDING purchase is no longer "still running".
STUCK_AFTER_SECONDS = 600


def _account(db: Session, tenant_id) -> InternetmarkeAccount | None:
    return db.query(InternetmarkeAccount).filter(InternetmarkeAccount.tenant_id == tenant_id).first()


def _require_account(db: Session, tenant_id) -> InternetmarkeAccount:
    account = _account(db, tenant_id)
    if not account:
        raise HTTPException(status_code=400, detail="Bitte zuerst deine Portokasse in den Einstellungen verbinden.")
    return account


def _login(account: InternetmarkeAccount):
    return internetmarke_service.login(decrypt_token(account.username_encrypted),
                                       decrypt_token(account.password_encrypted))


# What the samples show in the note, so the seller sees where it will be printed.
SAMPLE_NOTE = ["2 Stück", "Regal: A3-14"]
SAMPLE_ADDRESS = ["Max Mustermann", "Musterstraße 12", "10115 Berlin"]
BERLIN = ZoneInfo("Europe/Berlin")
NOTE_MAX_SHELF_LINES = 3


def _note_for_order(order: Order | None) -> list[str]:
    """For packing: how many pieces, and where they lie. The product's current shelf wins over the one
    saved with the order (it may have moved since), as on the orders page."""
    if order is None or not order.items:
        return []
    pieces = sum(item.quantity or 0 for item in order.items)
    shelves: dict[str, int] = {}
    for item in order.items:
        shelf = ((item.product.shelf_location if item.product else None) or item.shelf_location or "").strip()
        if shelf:
            shelves[shelf] = shelves.get(shelf, 0) + (item.quantity or 0)
    lines = [f"{pieces} Stück"]
    if len(shelves) == 1:
        lines.append(f"Regal: {next(iter(shelves))}")
    elif shelves:
        listed = list(shelves.items())
        lines += [f"Regal {shelf}: {count} Stk." for shelf, count in listed[:NOTE_MAX_SHELF_LINES]]
        if len(listed) > NOTE_MAX_SHELF_LINES:
            lines.append(f"+ {len(listed) - NOTE_MAX_SHELF_LINES} weitere")
    return lines


def _with_note(pdf: bytes, note: list[str] | None) -> bytes:
    if not note:
        return pdf
    try:
        return label_paper_service.add_note(pdf, note)
    except Exception:  # noqa: BLE001 - the stamp is paid for: print it without the note rather than lose it
        log.warning("could not write the note onto a stamp", exc_info=True)
        return pdf


def _for_paper(pdf: bytes, account: InternetmarkeAccount | None, note: list[str] | None = None) -> bytes:
    """A stamp as the seller set it up, with the packing note. The stored file stays as Deutsche Post sent it."""
    pdf = _with_note(pdf, note)
    if not account or not account.print_width_mm or not account.print_height_mm:
        return pdf
    try:
        return label_paper_service.place_pdf(
            pdf, (account.print_width_mm, account.print_height_mm),
            (account.print_zoom_percent or 100) / 100, account.print_turn)[0]
    except Exception:  # noqa: BLE001 - the stamp is paid for: print it unfitted rather than lose it
        log.warning("could not fit a stamp to the paper", exc_info=True)
        return pdf


def _print_settings(account: InternetmarkeAccount) -> dict:
    return {"paper_width_mm": account.print_width_mm, "paper_height_mm": account.print_height_mm,
            "zoom_percent": account.print_zoom_percent or 100, "turn": bool(account.print_turn)}


# Samples from Deutsche Post, kept briefly so that moving a slider does not ask again.
_samples: dict[tuple, tuple[float, bytes]] = {}
SAMPLE_SECONDS = 600


def _sample(account: InternetmarkeAccount, page_format_id: int) -> bytes:
    """Deutsche Post's sample as it will print: with the own-address setting, the stamp alone with
    a sample address printed next to it by NettoDesk."""
    layout = FRANKING_ZONE if account.own_address else ADDRESS_ZONE
    key = (str(account.id), page_format_id, layout)
    cached = _samples.get(key)
    if cached and time.monotonic() - cached[0] < SAMPLE_SECONDS:
        return cached[1]
    products = internetmarke_products.available()
    if not products:
        raise HTTPException(status_code=400, detail="Zurzeit ist keine Preisliste hinterlegt.")
    try:
        pdf = internetmarke_service.preview(_login(account), products[0].code, page_format_id, layout)
    except InternetmarkeError as exc:
        log.warning("stamp preview failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc))
    if layout == FRANKING_ZONE:
        try:
            pdf = label_paper_service.add_address(pdf, _sender_line(account), SAMPLE_ADDRESS)
        except ValueError as exc:
            log.warning("sample address could not be added: %s", exc)
            raise HTTPException(status_code=502, detail="Die Vorschau mit Adresse konnte nicht erstellt werden.")
    if len(_samples) >= 200:
        _samples.clear()
    _samples[key] = (time.monotonic(), pdf)
    return pdf


def _purchase_out(p: InternetmarkePurchase) -> dict:
    return {"id": str(p.id), "order_id": str(p.order_id) if p.order_id else None, "status": p.status,
            "product_code": p.product_code, "price_cents": p.price_cents, "shop_order_id": p.shop_order_id,
            "track_id": p.track_id, "voucher_id": p.voucher_id, "has_label": p.label_pdf is not None,
            "can_fetch_label": p.status == "BOUGHT" and p.label_pdf is None and p.label_link is not None,
            "created_at": p.created_at, "own_address": p.layout == FRANKING_ZONE, "spare": p.spare_since is not None,
            "previous_order_id": str(p.previous_order_id) if p.previous_order_id else None,
            "valid_until": _valid_until(p).isoformat() if p.created_at else None}


@router.get("/status")
def get_status(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Never returns the Portokasse credentials."""
    account = _account(db, current_user.tenant_id)
    return {
        "configured": internetmarke_service.is_configured(),
        "connected": account is not None,
        "page_format_id": account.page_format_id if account else None,
        "print_settings": _print_settings(account) if account else None,
        "print_mode": account.print_mode if account else "manual",
        "send_stamp_number": account.send_stamp_number if account else True,
        "own_address": account.own_address if account else False,
        "default_product_code": account.default_product_code if account else None,
        "default_intl_product_code": account.default_intl_product_code if account else None,
        "sender": None if not account else {
            "name": account.sender_name, "street": account.sender_street,
            "zip": account.sender_zip, "city": account.sender_city},
        "products": [{k: v for k, v in asdict(p).items() if k not in ("valid_from", "valid_to")}
                     for p in internetmarke_products.available()],
    }


@router.post("/connect")
@limiter.limit("5/minute")
def connect(request: Request, payload: InternetmarkeConnect,
            current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Stores the credentials only after Deutsche Post accepted them."""
    if not payload.accept_terms:
        raise HTTPException(status_code=400, detail=TERMS_REQUIRED)
    try:
        session = internetmarke_service.login(payload.username, payload.password)
    except InternetmarkeError as exc:
        # 409: the approval inside the Portokasse is missing (or the password is wrong), so the
        # page shows the approval step. Not 401, which the frontend treats as "logged out".
        raise HTTPException(status_code=409 if exc.status_code == 401 else 502, detail=str(exc))
    account = _account(db, current_user.tenant_id)
    if not account:
        account = InternetmarkeAccount(tenant_id=current_user.tenant_id)
        db.add(account)
    account.username_encrypted = encrypt_token(payload.username)
    account.password_encrypted = encrypt_token(payload.password)
    account.sender_name = payload.sender_name
    account.sender_street = payload.sender_street
    account.sender_zip = payload.sender_zip
    account.sender_city = payload.sender_city
    account.terms_accepted_at = datetime.now(timezone.utc)
    db.commit()
    return {"connected": True, "wallet_cents": session.wallet_cents}


@router.post("/disconnect")
def disconnect(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    account = _require_account(db, current_user.tenant_id)
    db.delete(account)
    db.commit()
    return {"connected": False}


@router.get("/page-formats")
@limiter.limit("10/minute")
def get_page_formats(request: Request, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    account = _require_account(db, current_user.tenant_id)
    try:
        session = _login(account)
        return {"wallet_cents": session.wallet_cents, "formats": internetmarke_service.page_formats(session)}
    except InternetmarkeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.get("/preview")
@limiter.limit("10/minute")
def get_preview(request: Request, page_format_id: int = Query(ge=1),
                current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """A free sample to try the printer with, set up like a real stamp. It is not postage."""
    account = _require_account(db, current_user.tenant_id)
    return Response(content=_for_paper(_sample(account, page_format_id), account, SAMPLE_NOTE),
                    media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="Vorschau-{page_format_id}.pdf"'})


@router.get("/print-preview")
@limiter.limit("60/minute")
def get_print_preview(request: Request, paper_width_mm: int = Query(ge=40, le=210),
                      paper_height_mm: int = Query(ge=30, le=300), zoom_percent: int = Query(100, ge=50, le=200),
                      turn: bool = False, current_user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    """A picture of the paper with the sample on it, with settings that are not saved yet."""
    account = _require_account(db, current_user.tenant_id)
    if account.page_format_id is None:
        raise HTTPException(status_code=400, detail="Bitte zuerst ein Druckformat wählen.")
    try:
        pdf, applied = label_paper_service.place_pdf(
            _with_note(_sample(account, account.page_format_id), SAMPLE_NOTE),
            (paper_width_mm, paper_height_mm), zoom_percent / 100, turn)
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"image": base64.b64encode(label_paper_service.render_png(pdf)).decode(),
            "applied_percent": round(applied * 100)}


@router.put("/print-settings")
def set_print_settings(payload: InternetmarkePrintSettings,
                       current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    account = _require_account(db, current_user.tenant_id)
    if (payload.paper_width_mm is None) != (payload.paper_height_mm is None):
        raise HTTPException(status_code=400, detail="Bitte Breite und Höhe angeben.")
    account.print_width_mm = payload.paper_width_mm
    account.print_height_mm = payload.paper_height_mm
    account.print_zoom_percent = payload.zoom_percent
    account.print_turn = payload.turn
    db.commit()
    return _print_settings(account)


@router.put("/page-format")
def set_page_format(payload: InternetmarkePageFormat,
                    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    account = _require_account(db, current_user.tenant_id)
    account.page_format_id = payload.page_format_id
    db.commit()
    return {"page_format_id": account.page_format_id}


def _receiver(order: Order) -> dict:
    required = (order.recipient_name, order.recipient_street1, order.recipient_zip, order.recipient_city)
    if not all(value and value.strip() for value in required):
        raise HTTPException(status_code=400, detail="Für diese Bestellung fehlt eine vollständige Lieferadresse.")
    country = _to_alpha3(order.recipient_country_code)
    if len(country) != 3:
        raise HTTPException(status_code=400, detail="Dieses Zielland wird noch nicht unterstützt.")
    receiver = {"name": order.recipient_name.strip(), "addressLine1": order.recipient_street1.strip(),
                "postalCode": order.recipient_zip.strip(), "city": order.recipient_city.strip(), "country": country}
    if order.recipient_street2 and order.recipient_street2.strip():
        receiver["additionalName"] = order.recipient_street2.strip()
    return receiver


def _sender_line(account: InternetmarkeAccount) -> str:
    return f"{account.sender_name}, {account.sender_street}, {account.sender_zip} {account.sender_city}"


def _address_lines(order: Order | None) -> list[str] | None:
    """The receiver as NettoDesk prints it next to a stamp, or None where Deutsche Post must print it:
    abroad (country names and formats), or a character the label font cannot print exactly."""
    if order is None or (order.recipient_country_code or "DE").upper() != "DE":
        return None
    parts = [order.recipient_name, order.recipient_street2, order.recipient_street1,
             f"{(order.recipient_zip or '').strip()} {(order.recipient_city or '').strip()}"]
    if not all(value and value.strip() for value in (order.recipient_name, order.recipient_street1,
                                                     order.recipient_zip, order.recipient_city)):
        return None
    lines = [part.strip() for part in parts if part and part.strip()]
    return lines if all(label_paper_service.printable_in_label(line) for line in lines) else None


def _can_print_address(account: InternetmarkeAccount, order: Order, product) -> bool:
    """A stamp without the address fits this order: a plain domestic letter (an Einschreiben's number
    belongs to one letter), with an address and sender NettoDesk can print exactly."""
    return (not product.tracking and not product.international and _address_lines(order) is not None
            and label_paper_service.printable_in_label(_sender_line(account)))


def _layout_for(account: InternetmarkeAccount, order: Order, product) -> str:
    return FRANKING_ZONE if account.own_address and _can_print_address(account, order, product) else ADDRESS_ZONE


def _valid_until(purchase: InternetmarkePurchase) -> date:
    """AGB INTERNETMARKE 2(3): a stamp is valid until the end of the third year after the year it was bought."""
    bought = purchase.created_at or datetime.now(timezone.utc)
    return date(bought.astimezone(BERLIN).year + 3, 12, 31)


class LabelNotPrintable(Exception):
    pass


def _label(db: Session, purchase: InternetmarkePurchase, order: Order | None) -> bytes:
    """What goes to the paper before fitting: Deutsche Post's file, plus the address for a stamp bought
    without one. Raises LabelNotPrintable rather than print a stamp without its address."""
    if purchase.layout != FRANKING_ZONE:
        return purchase.label_pdf
    account = _account(db, purchase.tenant_id)
    lines = _address_lines(order)
    if account is None or lines is None:
        raise LabelNotPrintable("Für diese Bestellung kann NettoDesk die Adresse nicht neben die Marke drucken.")
    try:
        return label_paper_service.add_address(purchase.label_pdf, _sender_line(account), lines)
    except Exception as exc:  # noqa: BLE001 - never print the stamp without the address instead
        log.warning("address could not be added to purchase %s", purchase.id, exc_info=True)
        raise LabelNotPrintable("Die Adresse konnte nicht neben die Marke gedruckt werden.") from exc


# A stamp bought unattended is printed later only while it is fresh; an older one is left for the button.
CATCH_UP_HOURS = 48


def _add_print_job(base_url: str, db: Session, purchase: InternetmarkePurchase, agent: PrintAgent,
                   order: Order, created_at=None) -> str:
    """One job for exactly this purchase's own label, tied to the order the purchase was made for.
    Raises LabelNotPrintable (before anything is changed) if the address cannot go next to the stamp."""
    label = _label(db, purchase, order)
    job_id = uuid.uuid4()
    job = PrintJob(id=job_id, tenant_id=purchase.tenant_id, print_agent_id=agent.id, order_id=purchase.order_id,
                   label_pdf_url=f"{base_url.rstrip('/')}/print-jobs/{job_id}/label",
                   label_pdf_data=_for_paper(label, _account(db, purchase.tenant_id), _note_for_order(order)),
                   rotation_degrees=0, label_format="4x6", status="pending")
    if created_at is not None:
        job.created_at = created_at  # keeps waiting stamps in the order they were bought
    db.add(job)
    purchase.awaiting_print_since = None
    order.status = "ready_to_print"
    return str(job_id)


def _queue_print(base_url: str, db: Session, purchase: InternetmarkePurchase,
                 wait_if_offline: bool = False) -> str | None:
    """Sends a bought label to the printer. Without an agent it stays available as a download.
    wait_if_offline: nobody is watching (automatic mode), so the label is printed as soon as the
    print program asks for work again."""
    agent = (db.query(PrintAgent)
             .filter(PrintAgent.tenant_id == purchase.tenant_id, PrintAgent.status != "disabled")
             .order_by(PrintAgent.last_seen_at.desc().nullslast()).first())
    order = db.get(Order, purchase.order_id) if purchase.order_id else None
    if not order:
        return None
    try:
        _label(db, purchase, order)
    except LabelNotPrintable:
        return None  # never a stamp without its address, now or later
    if not agent or not agent_idle_cache.is_online(agent.id):
        # A job for a program that is not running would just wait, and the buyer would think it printed.
        if wait_if_offline:
            purchase.awaiting_print_since = datetime.now(timezone.utc)
            db.commit()
            agent_idle_cache.forget()  # the program's next "anything to print?" must look at the database
        return None
    job_id = _add_print_job(base_url, db, purchase, agent, order)
    db.commit()
    return job_id


def queue_waiting_stamps(db: Session, agent: PrintAgent) -> int:
    """Called when this seller's print program asks for work: stamps bought unattended while it was not
    running are sent now, oldest first. Each one only for its own order, and never one whose order was
    printed, shipped, canceled or refunded in the meantime, or that got a print job since. Never raises."""
    try:
        waiting = (db.query(InternetmarkePurchase)
                   .filter(InternetmarkePurchase.tenant_id == agent.tenant_id,
                           InternetmarkePurchase.awaiting_print_since.isnot(None))
                   .order_by(InternetmarkePurchase.created_at.asc()).all())
        if not waiting:
            return 0
        oldest_allowed = datetime.now(timezone.utc) - timedelta(hours=CATCH_UP_HOURS)
        base_url = settings.public_base_url
        queued = 0
        for purchase in waiting:
            order = db.get(Order, purchase.order_id) if purchase.order_id else None
            fresh = purchase.awaiting_print_since >= oldest_allowed
            printable = (purchase.status == "BOUGHT" and purchase.label_pdf is not None and order is not None
                         and order.tenant_id == purchase.tenant_id
                         and order.status not in ("printed", "shipped", "canceled")
                         and not order_money.fully_refunded(order))
            already_sent = order is not None and db.query(PrintJob.id).filter(
                PrintJob.order_id == order.id, PrintJob.created_at >= purchase.created_at).first() is not None
            if fresh and printable and not already_sent:
                try:
                    _add_print_job(base_url, db, purchase, agent, order, created_at=purchase.created_at)
                    queued += 1
                    continue
                except LabelNotPrintable:
                    pass
            purchase.awaiting_print_since = None  # left for the button on the orders page
        db.commit()
        if queued:
            log.info("sent %s waiting stamp(s) to print agent %s", queued, agent.id)
        return queued
    except Exception:  # noqa: BLE001 - the program's poll must keep working
        db.rollback()
        log.exception("waiting stamps for print agent %s not sent", agent.id)
        return 0


def _fetch_label(base_url: str, db: Session, purchase: InternetmarkePurchase, wait_if_offline: bool = False) -> dict:
    """The stamp is paid at this point, so a failed download must never look like a failed purchase."""
    try:
        purchase.label_pdf = internetmarke_service.download_label(purchase.label_link)
    except InternetmarkeError as exc:
        log.warning("label download failed for purchase %s", purchase.id, exc_info=True)
        return {**_purchase_out(purchase), "print_job_id": None,
                "message": f"Die Marke ist bezahlt. {exc} Bitte \"Etikett erneut laden\" - nicht neu kaufen."}
    db.commit()
    problem = _label_problem(db, purchase)
    if problem:
        return {**_purchase_out(purchase), "print_job_id": None,
                "message": f"Die Marke ist bezahlt. {problem} Bitte das PDF laden und die Adresse von Hand schreiben."}
    job_id = _queue_print(base_url, db, purchase, wait_if_offline)
    return {**_purchase_out(purchase), "print_job_id": job_id,
            "message": "Marke gekauft und an den Drucker gesendet." if job_id
                       else "Marke gekauft. Das Druckprogramm läuft nicht - das PDF wird heruntergeladen. Bitte das Druckprogramm starten."}


def _label_problem(db: Session, purchase: InternetmarkePurchase) -> str | None:
    order = db.get(Order, purchase.order_id) if purchase.order_id else None
    try:
        _label(db, purchase, order)
    except LabelNotPrintable as exc:
        return str(exc)
    return None


def _check_product_for_order(order: Order, product) -> None:
    if product.international != ((order.recipient_country_code or "DE").upper() != "DE"):
        raise HTTPException(status_code=400, detail="Dieses Porto passt nicht zum Zielland (Inland/Ausland).")


def _execute_buy(base_url: str, db: Session, account: InternetmarkeAccount, order: Order, product,
                 terms_accepted_at, unattended: bool = False) -> dict:
    """Pays for one stamp and sends it to the printer. The one place where money is spent."""
    receiver = _receiver(order)
    if db.query(InternetmarkePurchase.id).filter(
            InternetmarkePurchase.order_id == order.id,
            InternetmarkePurchase.status.in_(BLOCKING_STATES)).first():
        raise HTTPException(status_code=409, detail="Für diese Bestellung gibt es bereits einen Kauf.")
    plan_limit.ensure_can_print(db, account.tenant_id, order.id)  # before any money is spent
    spare = _take_spare(db, account, order, product)
    if spare is not None:
        return {**_fetch_label_kept(base_url, db, spare, unattended), "wallet_cents": None}
    layout = _layout_for(account, order, product)
    sender = {"name": account.sender_name, "addressLine1": account.sender_street,
              "postalCode": account.sender_zip, "city": account.sender_city, "country": "DEU"}

    try:
        session = _login(account)
        if session.wallet_cents is not None and session.wallet_cents < product.price_cents:
            raise InternetmarkeError("Das Guthaben deiner Portokasse reicht nicht aus.")
        shop_order_id = internetmarke_service.create_cart(session)
    except InternetmarkeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    purchase = InternetmarkePurchase(
        tenant_id=account.tenant_id, order_id=order.id, shop_order_id=shop_order_id,
        product_code=product.code, price_cents=product.price_cents, status="PENDING",
        terms_accepted_at=terms_accepted_at, layout=FRANKING_ZONE if layout == FRANKING_ZONE else None)
    db.add(purchase)
    try:
        db.commit()  # on record before any money moves; a parallel click fails here
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Für diese Bestellung läuft bereits ein Kauf.")

    try:
        result = internetmarke_service.checkout(session, shop_order_id, product.code, product.price_cents,
                                                account.page_format_id, sender,
                                                receiver if layout == ADDRESS_ZONE else None, layout)
    except InternetmarkeOutcomeUnknown as exc:
        purchase.status, purchase.error = "UNKNOWN", str(exc)
        db.commit()
        raise HTTPException(status_code=502, detail=(
            f"{exc} Es ist unklar, ob bezahlt wurde. Bitte NICHT erneut kaufen, sondern in der Portokasse unter "
            f"Buchungen nach der Bestellnummer {shop_order_id} sehen."))
    except InternetmarkeError as exc:
        purchase.status, purchase.error = "FAILED", str(exc)
        db.commit()
        raise HTTPException(status_code=502, detail=str(exc))

    purchase.status = "BOUGHT"
    purchase.label_link = result.label_link
    purchase.voucher_id = result.voucher_id
    purchase.track_id = result.track_id
    if result.track_id and not order.tracking_number:
        order.tracking_number = result.track_id[:50]
    db.commit()
    return {**_fetch_label(base_url, db, purchase, wait_if_offline=unattended), "wallet_cents": result.wallet_cents}


def _take_spare(db: Session, account: InternetmarkeAccount, order: Order, product) -> InternetmarkePurchase | None:
    """A kept stamp of exactly this product and price (an older price is no longer enough postage),
    still valid, given to the order instead of buying a new one. Oldest first."""
    if not _can_print_address(account, order, product):
        return None
    today = datetime.now(BERLIN).date()
    candidates = (db.query(InternetmarkePurchase)
                  .filter(InternetmarkePurchase.tenant_id == account.tenant_id,
                          InternetmarkePurchase.status == "BOUGHT",
                          InternetmarkePurchase.spare_since.isnot(None),
                          InternetmarkePurchase.order_id.is_(None),
                          InternetmarkePurchase.layout == FRANKING_ZONE,
                          InternetmarkePurchase.product_code == product.code,
                          InternetmarkePurchase.price_cents == product.price_cents,
                          InternetmarkePurchase.label_pdf.isnot(None))
                  .order_by(InternetmarkePurchase.created_at.asc())
                  .with_for_update(skip_locked=True).all())  # two orders at once never get the same stamp
    spare = next((c for c in candidates if _valid_until(c) >= today), None)
    if spare is None:
        return None  # nothing changed; the purchase's own commit ends the transaction
    spare.order_id = order.id
    spare.spare_since = None
    spare.reassigned_at = datetime.now(timezone.utc)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Für diese Bestellung läuft bereits ein Kauf.")
    return spare


def _fetch_label_kept(base_url: str, db: Session, purchase: InternetmarkePurchase, unattended: bool = False) -> dict:
    result = _fetch_label(base_url, db, purchase, wait_if_offline=unattended)
    if result.get("print_job_id"):
        result["message"] = "Aufgehobene Marke verwendet (nichts neu gekauft) und an den Drucker gesendet."
    elif not _label_problem(db, purchase):
        result["message"] = ("Aufgehobene Marke verwendet (nichts neu gekauft). Das Druckprogramm läuft nicht - "
                             "das PDF wird heruntergeladen.")
    return result


def _keep_problem(purchase: InternetmarkePurchase, order: Order | None, cancelling: bool = False) -> str | None:
    """Why this stamp cannot be kept for another order, or None. cancelling: the order is about to be cancelled."""
    if purchase.status != "BOUGHT" or purchase.layout != FRANKING_ZONE:
        return "Nur Marken, die ohne Adresse gekauft wurden, können für eine andere Bestellung aufgehoben werden."
    if purchase.spare_since is not None:
        return "Diese Marke ist schon aufgehoben."
    if purchase.label_pdf is None:
        return "Die Datei dieser Marke ist nicht mehr gespeichert."
    if purchase.created_at and _valid_until(purchase) < datetime.now(BERLIN).date():
        return "Diese Marke ist nicht mehr gültig."
    if order is None or not (cancelling or order.status == "canceled" or order_money.fully_refunded(order)):
        return "Nur bei stornierten oder voll erstatteten Bestellungen."
    return None


def _open_order(db: Session, tenant_id, order_id) -> Order:
    order = db.query(Order).filter(Order.id == order_id, Order.tenant_id == tenant_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status == "canceled":
        raise HTTPException(status_code=400, detail="Diese Bestellung wurde storniert.")
    return order


@router.post("/orders/{order_id}/buy", status_code=201)
@limiter.limit("20/minute")
def buy(request: Request, order_id: uuid.UUID, payload: InternetmarkeBuy,
        current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not payload.accept_terms:
        raise HTTPException(status_code=400, detail=TERMS_REQUIRED)
    account = _require_account(db, current_user.tenant_id)
    if account.page_format_id is None:
        raise HTTPException(status_code=400, detail="Bitte zuerst in den Einstellungen ein Druckformat wählen.")
    order = _open_order(db, current_user.tenant_id, order_id)
    product = next((p for p in internetmarke_products.available() if p.code == payload.product_code), None)
    if not product:
        raise HTTPException(status_code=400, detail="Dieses Porto-Produkt ist nicht verfügbar.")
    if product.price_cents != payload.price_cents:
        raise HTTPException(status_code=409, detail="Der Preis hat sich geändert. Bitte die Seite neu laden.")
    _check_product_for_order(order, product)
    return _execute_buy(str(request.base_url), db, account, order, product, datetime.now(timezone.utc))


# ---- which stamp an order gets: the product's tiers by number of pieces ----

def _no(reason: str) -> dict:
    return {"ok": False, "reason": reason}


def _plan(order: Order, items: list, tiers: list, products: dict | None = None, account=None) -> dict:
    """{"ok": True, "product": Product, ...} or {"ok": False, "reason": ...}. Nothing is bought here."""
    if not items or any(item.product_id is None for item in items):
        return _no("Die Bestellung enthält eine Position ohne Produkt.")
    quantity = sum(item.quantity or 1 for item in items)
    product_ids = {item.product_id for item in items}
    if len(product_ids) == 1:
        return _plan_one(order, next(iter(product_ids)), quantity, tiers, products, account)
    return _plan_mixed(order, items, quantity, tiers, products or {})


def _plan_one(order: Order, product_id, quantity: int, tiers: list, products: dict | None, account) -> dict:
    """One product: its own tiers by number of pieces, else its weight, else the seller's usual stamp."""
    own = sorted((t for t in tiers if t.product_id == product_id), key=lambda t: t.min_quantity)
    if not own:
        item_product = (products or {}).get(product_id)
        if item_product is not None and item_product.weight_kg:
            return _plan_by_weight(order, item_product, quantity)
        usual = _plan_by_default(order, account)
        if usual:
            return usual
        return _no("Für dieses Produkt ist noch kein Porto eingerichtet (Produkte > Bearbeiten > Porto).")
    fitting = [t for t in own if t.min_quantity <= quantity]
    if not fitting:
        return _no(f"Für {quantity} Stück ist keine Porto-Stufe eingerichtet.")
    # Above the last tier the last tier still applies: "ab 10 Stück" covers every larger order.
    tier = fitting[-1]
    abroad = (order.recipient_country_code or "DE").upper() != "DE"
    code = tier.intl_product_code if abroad else tier.product_code
    if not code:
        return _no("Für Lieferungen ins Ausland ist bei diesem Produkt kein Porto eingerichtet.")
    product = next((p for p in internetmarke_products.available() if p.code == code), None)
    if not product:
        return _no("Das eingerichtete Porto ist nicht mehr in der Preisliste.")
    return {"ok": True, "product": product}


def _plan_mixed(order: Order, items: list, quantity: int, tiers: list, products: dict) -> dict:
    """
    Several different products in one order. A product with own tiers is judged as if all pieces of the
    order were of it. If every product has a weight, the real total weight is judged too; otherwise a product
    known only by its weight is judged with all pieces at its own weight. The dearest of these stamps is
    taken, so the letter is never too small. The seller's usual stamp is not used here: it says nothing
    about how big the order is.
    """
    product_ids = {item.product_id for item in items}
    with_tiers = {t.product_id for t in tiers}
    weighed = [products.get(item.product_id) for item in items]
    all_weighed = all(p is not None and p.weight_kg for p in weighed)
    candidates = []
    for product_id in product_ids:
        if all_weighed and product_id not in with_tiers:
            continue  # covered by the total weight below
        plan = _plan_one(order, product_id, quantity, tiers, products, None)
        if not plan["ok"]:
            return _no("Mehrere verschiedene Produkte, und nicht für jedes ist Porto eingerichtet - "
                       "bitte das Porto selbst wählen.")
        candidates.append(plan)
    if all_weighed:
        weight = round(sum(float(products[i.product_id].weight_kg) * 1000 * (i.quantity or 1) for i in items)
                       + max(p.postage_packaging_g or 0 for p in weighed))
        abroad = (order.recipient_country_code or "DE").upper() != "DE"
        chosen, reason = postage_auto.choose(weight, any(p.postage_tracked for p in weighed), abroad)
        if not chosen:
            return _no(reason)
        candidates.append({"ok": True, "product": chosen, "weight_g": weight})
    best = max(candidates, key=lambda plan: plan["product"].price_cents)
    return {**best, "mixed": True}


def remember_plan(order: Order, plan: dict) -> bool:
    """Writes the stamp the order gets (or why it needs the seller's choice) into the order itself.
    True if anything changed."""
    if plan["ok"]:
        values = (plan["product"].code, plan["product"].price_cents, None)
    else:
        values = (None, None, plan["reason"][:255])
    if (order.postage_code, order.postage_price_cents, order.postage_reason) == values:
        return False
    order.postage_code, order.postage_price_cents, order.postage_reason = values
    return True


def remember_plans(db: Session, tenant_id, order_ids) -> None:
    """Called as soon as new orders arrive, so each order carries its stamp and price from the start.
    Never raises: the order import must not fail because of this."""
    try:
        for order_id in order_ids:
            order = db.get(Order, order_id)
            if order is not None and order.tenant_id == tenant_id:
                remember_plan(order, plan_for_order(db, order))
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        log.exception("could not store the planned stamps")


def _plan_by_default(order: Order, account) -> dict | None:
    """The seller's usual stamp from the settings, for a product with neither tiers nor weight."""
    if account is None:
        return None
    abroad = (order.recipient_country_code or "DE").upper() != "DE"
    code = account.default_intl_product_code if abroad else account.default_product_code
    product = next((p for p in internetmarke_products.available() if p.code == code), None) if code else None
    return {"ok": True, "product": product, "is_default": True} if product else None


def _plan_by_weight(order: Order, item_product, quantity: int) -> dict:
    """No own tiers: the weight of the pieces plus the packaging picks the cheapest stamp that fits."""
    weight = postage_auto.total_weight_g(float(item_product.weight_kg) * 1000,
                                         item_product.postage_packaging_g or 0, quantity)
    abroad = (order.recipient_country_code or "DE").upper() != "DE"
    chosen, reason = postage_auto.choose(weight, bool(item_product.postage_tracked), abroad,
                                         item_product.length_cm, item_product.width_cm, item_product.height_cm)
    if not chosen:
        return {"ok": False, "reason": reason}
    return {"ok": True, "product": chosen, "weight_g": weight}


def _products_of(db: Session, tenant_id, product_ids) -> dict:
    ids = {i for i in product_ids if i}
    if not ids:
        return {}
    return {p.id: p for p in db.query(Product).filter(Product.tenant_id == tenant_id, Product.id.in_(ids)).all()}


def plan_for_order(db: Session, order: Order) -> dict:
    items = db.query(OrderItem).filter(OrderItem.order_id == order.id).all()
    tiers = db.query(ProductPostageTier).filter(
        ProductPostageTier.tenant_id == order.tenant_id,
        ProductPostageTier.product_id.in_({i.product_id for i in items if i.product_id})).all() if items else []
    return _plan(order, items, tiers, _products_of(db, order.tenant_id, [i.product_id for i in items]),
                 _account(db, order.tenant_id))


@router.get("/orders-plan")
def orders_plan(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """For the orders page: what a one-click print would buy, or why it needs the seller's choice."""
    orders = (db.query(Order).filter(Order.tenant_id == current_user.tenant_id,
                                     Order.status.in_(("new", "ready_to_print")))
              .order_by(Order.ordered_at.desc().nullslast()).limit(300).all())
    ids = [o.id for o in orders]
    items = db.query(OrderItem).filter(OrderItem.order_id.in_(ids)).all() if ids else []
    tiers = db.query(ProductPostageTier).filter(ProductPostageTier.tenant_id == current_user.tenant_id).all()
    by_order: dict = {}
    for item in items:
        by_order.setdefault(item.order_id, []).append(item)
    products = _products_of(db, current_user.tenant_id, [i.product_id for i in items])
    account = _account(db, current_user.tenant_id)
    result = {}
    changed = False
    for order in orders:
        plan = _plan(order, by_order.get(order.id, []), tiers, products, account)
        # Tiers, weights or the price list may have changed since the order arrived: keep the order up to date.
        changed = remember_plan(order, plan) or changed
        result[str(order.id)] = ({"ok": True, "code": plan["product"].code, "name": plan["product"].name,
                                  "price_cents": plan["product"].price_cents, "weight_g": plan.get("weight_g"),
                                  "is_default": plan.get("is_default", False), "mixed": plan.get("mixed", False)}
                                 if plan["ok"] else {"ok": False, "reason": plan["reason"]})
    if changed:
        db.commit()
    return result


@router.put("/default-postage")
def set_default_postage(payload: DefaultPostage,
                        current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    account = _require_account(db, current_user.tenant_id)
    known = {p.code: p for p in internetmarke_products.available()}
    if payload.product_code and (payload.product_code not in known or known[payload.product_code].international):
        raise HTTPException(status_code=400, detail="Für Deutschland bitte ein Inlands-Porto wählen.")
    if payload.intl_product_code and (payload.intl_product_code not in known
                                      or not known[payload.intl_product_code].international):
        raise HTTPException(status_code=400, detail="Für das Ausland bitte ein Auslands-Porto wählen.")
    account.default_product_code = payload.product_code
    account.default_intl_product_code = payload.intl_product_code
    db.commit()
    return {"default_product_code": account.default_product_code,
            "default_intl_product_code": account.default_intl_product_code}


@router.put("/send-stamp-number")
def set_send_stamp_number(payload: InternetmarkeSendStampNumber,
                          current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    account = _require_account(db, current_user.tenant_id)
    account.send_stamp_number = payload.send
    db.commit()
    return {"send_stamp_number": account.send_stamp_number}


@router.put("/own-address")
def set_own_address(payload: InternetmarkeOwnAddress,
                    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """New stamps without the address in them; NettoDesk prints the address next to the stamp."""
    account = _require_account(db, current_user.tenant_id)
    account.own_address = payload.own_address
    db.commit()
    return {"own_address": account.own_address}


@router.put("/print-mode")
def set_print_mode(payload: InternetmarkePrintMode,
                   current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    account = _require_account(db, current_user.tenant_id)
    if payload.mode == "auto" and account.page_format_id is None:
        raise HTTPException(status_code=400, detail="Bitte zuerst ein Druckformat wählen.")
    account.print_mode = payload.mode
    db.commit()
    return {"print_mode": account.print_mode}


def _own_product(db: Session, tenant_id, product_id) -> Product:
    product = db.query(Product).filter(Product.id == product_id, Product.tenant_id == tenant_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Produkt nicht gefunden.")
    return product


def _tiers_out(rows) -> list[dict]:
    return [{"min_quantity": t.min_quantity, "product_code": t.product_code,
             "intl_product_code": t.intl_product_code} for t in sorted(rows, key=lambda t: t.min_quantity)]


@router.get("/products/{product_id}/tiers")
def get_tiers(product_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _own_product(db, current_user.tenant_id, product_id)
    rows = db.query(ProductPostageTier).filter(ProductPostageTier.product_id == product_id,
                                               ProductPostageTier.tenant_id == current_user.tenant_id).all()
    return {"tiers": _tiers_out(rows)}


@router.get("/products/{product_id}/postage-weight")
def get_postage_weight(product_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    product = _own_product(db, current_user.tenant_id, product_id)
    return {"piece_weight_g": round(float(product.weight_kg) * 1000) if product.weight_kg else None,
            "packaging_g": product.postage_packaging_g, "tracked": bool(product.postage_tracked)}


@router.put("/products/{product_id}/postage-weight")
def set_postage_weight(product_id: uuid.UUID, payload: PostageWeight,
                       current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    product = _own_product(db, current_user.tenant_id, product_id)
    product.weight_kg = (payload.piece_weight_g / 1000) if payload.piece_weight_g else None
    product.postage_packaging_g = payload.packaging_g
    product.postage_tracked = payload.tracked
    db.commit()
    return {"piece_weight_g": payload.piece_weight_g, "packaging_g": payload.packaging_g, "tracked": payload.tracked}


@router.put("/products/{product_id}/tiers")
def set_tiers(product_id: uuid.UUID, payload: PostageTiers,
              current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _own_product(db, current_user.tenant_id, product_id)
    known = {p.code: p for p in internetmarke_products.PRODUCTS}
    if len({t.min_quantity for t in payload.tiers}) != len(payload.tiers):
        raise HTTPException(status_code=400, detail="Jede Stückzahl darf nur einmal vorkommen.")
    if payload.tiers and min(t.min_quantity for t in payload.tiers) != 1:
        # Otherwise an order with fewer pieces than the first tier would have no stamp at all.
        raise HTTPException(status_code=400, detail="Die erste Stufe muss bei 1 Stück beginnen.")
    for tier in payload.tiers:
        home, abroad = known.get(tier.product_code), known.get(tier.intl_product_code) if tier.intl_product_code else None
        if not home or home.international:
            raise HTTPException(status_code=400, detail="Für Deutschland bitte ein Inlands-Porto wählen.")
        if tier.intl_product_code and (not abroad or not abroad.international):
            raise HTTPException(status_code=400, detail="Für das Ausland bitte ein Auslands-Porto wählen.")
    db.query(ProductPostageTier).filter(ProductPostageTier.product_id == product_id,
                                        ProductPostageTier.tenant_id == current_user.tenant_id).delete()
    for tier in payload.tiers:
        db.add(ProductPostageTier(tenant_id=current_user.tenant_id, product_id=product_id,
                                  min_quantity=tier.min_quantity, product_code=tier.product_code,
                                  intl_product_code=tier.intl_product_code))
    db.commit()
    rows = db.query(ProductPostageTier).filter(ProductPostageTier.product_id == product_id).all()
    return {"tiers": _tiers_out(rows)}


@router.post("/orders/{order_id}/print-stamp", status_code=201)
@limiter.limit("20/minute")
def print_stamp(request: Request, order_id: uuid.UUID, payload: InternetmarkeChoice | None = None,
                current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """One click: buy the stamp shown next to the order, address it and print it.
    The orders page sends the stamp the seller sees there (the product's tier, or the one they picked
    instead); without it the product's tiers decide. 422 means the seller has to choose the stamp
    (mixed products, no tier set up)."""
    account = _require_account(db, current_user.tenant_id)
    if account.page_format_id is None:
        raise HTTPException(status_code=400, detail="Bitte zuerst in den Einstellungen ein Druckformat wählen.")
    order = _open_order(db, current_user.tenant_id, order_id)
    if payload is not None:
        product = next((p for p in internetmarke_products.available() if p.code == payload.product_code), None)
        if not product:
            raise HTTPException(status_code=400, detail="Dieses Porto-Produkt ist nicht verfügbar.")
        if product.price_cents != payload.price_cents:
            raise HTTPException(status_code=409, detail="Der Preis hat sich geändert. Bitte die Seite neu laden.")
        _check_product_for_order(order, product)
        return _execute_buy(str(request.base_url), db, account, order, product, account.terms_accepted_at)
    plan = plan_for_order(db, order)
    if not plan["ok"]:
        raise HTTPException(status_code=422, detail=plan["reason"])
    return _execute_buy(str(request.base_url), db, account, order, plan["product"], account.terms_accepted_at)


MAX_AUTO_PER_RUN = 20


def auto_print_orders(db: Session, tenant_id, order_ids) -> None:
    """Called after new orders arrived. Only for sellers who chose "automatic"; orders that need the
    seller's choice, or that fail, are left for the orders page. Never raises."""
    try:
        account = _account(db, tenant_id)
        if not account or account.print_mode != "auto" or account.page_format_id is None:
            return
        for order_id in list(order_ids)[:MAX_AUTO_PER_RUN]:
            try:
                order = db.get(Order, order_id)
                if not order or order.status in ("canceled", "shipped") or getattr(order, "fully_refunded", False):
                    continue
                plan = plan_for_order(db, order)
                if not plan["ok"]:
                    log.info("auto stamp skipped for order %s: %s", order_id, plan["reason"])
                    continue
                if plan.get("is_default"):
                    # Money is only spent unattended where the seller set up this very product.
                    log.info("auto stamp skipped for order %s: only the default stamp applies", order_id)
                    continue
                if plan.get("mixed"):
                    # Several products: the stamp is a careful guess, so the seller confirms it with one click.
                    log.info("auto stamp skipped for order %s: several different products", order_id)
                    continue
                _execute_buy(settings.public_base_url, db, account, order, plan["product"], account.terms_accepted_at,
                             unattended=True)
            except HTTPException as exc:
                db.rollback()
                log.warning("auto stamp for order %s not done: %s", order_id, exc.detail)
            except Exception:  # noqa: BLE001 - one order must not stop the others
                db.rollback()
                log.exception("auto stamp for order %s failed", order_id)
    except Exception:  # noqa: BLE001 - order import must never fail because of stamps
        db.rollback()
        log.exception("auto stamps failed")


@router.post("/orders/{order_id}/report-to-ebay")
@limiter.limit("30/minute")
def report_to_ebay(request: Request, order_id: uuid.UUID,
                   current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Tells eBay again that a printed order has shipped, with its stamp's number - for when it failed
    after printing (for example while the eBay connection had run out)."""
    order = db.query(Order).filter(Order.id == order_id, Order.tenant_id == current_user.tenant_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Bestellung nicht gefunden.")
    if order.status == "shipped":
        return {"status": "shipped", "tracking_number": order.tracking_number}
    if order.status != "printed":
        raise HTTPException(status_code=400, detail="Nur gedruckte Bestellungen können gemeldet werden.")
    result = stamp_ship_service.ship_printed_order(order.id, db)
    db.refresh(order)
    if result == "shipped":
        return {"status": order.status, "tracking_number": order.tracking_number}
    if result.startswith("skipped:") and not order.ebay_report_error:
        raise HTTPException(status_code=400, detail="Für diese Bestellung gibt es keine Marke, die an eBay gemeldet werden kann.")
    raise HTTPException(status_code=502, detail=order.ebay_report_error or "eBay-Meldung fehlgeschlagen.")


@router.post("/purchases/{purchase_id}/print")
@limiter.limit("20/minute")
def print_again(request: Request, purchase_id: uuid.UUID,
                current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Sends an already bought stamp to the printer again."""
    purchase = _own_purchase(db, current_user.tenant_id, purchase_id)
    if purchase.status != "BOUGHT" or purchase.label_pdf is None:
        raise HTTPException(status_code=400, detail="Für diesen Kauf gibt es kein Etikett zum Drucken.")
    if purchase.spare_since is not None or purchase.order_id is None:
        raise HTTPException(status_code=400, detail="Diese Marke ist aufgehoben und gehört zu keiner Bestellung.")
    problem = _label_problem(db, purchase)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    job_id = _queue_print(str(request.base_url), db, purchase)
    if not job_id:
        raise HTTPException(status_code=400, detail="Das Druckprogramm läuft nicht - bitte starten und noch einmal versuchen.")
    return {"print_job_id": job_id, "message": "An den Drucker gesendet."}


@router.get("/purchases")
def list_purchases(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = (db.query(InternetmarkePurchase).filter(InternetmarkePurchase.tenant_id == current_user.tenant_id)
            .order_by(InternetmarkePurchase.created_at.desc()).limit(200).all())
    return [_purchase_out(p) for p in rows]


def _own_purchase(db: Session, tenant_id, purchase_id) -> InternetmarkePurchase:
    purchase = db.query(InternetmarkePurchase).filter(
        InternetmarkePurchase.id == purchase_id, InternetmarkePurchase.tenant_id == tenant_id).first()
    if not purchase:
        raise HTTPException(status_code=404, detail="Kauf nicht gefunden.")
    return purchase


@router.post("/purchases/{purchase_id}/fetch-label")
@limiter.limit("10/minute")
def fetch_label_again(request: Request, purchase_id: uuid.UUID,
                      current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    purchase = _own_purchase(db, current_user.tenant_id, purchase_id)
    if purchase.status != "BOUGHT" or purchase.label_pdf is not None or not purchase.label_link:
        raise HTTPException(status_code=400, detail="Für diesen Kauf gibt es nichts nachzuladen.")
    return _fetch_label(str(request.base_url), db, purchase)


@router.post("/purchases/{purchase_id}/not-charged")
def confirm_not_charged(purchase_id: uuid.UUID,
                        current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The seller checked the Portokasse and nothing was booked: the order may be bought again."""
    purchase = _own_purchase(db, current_user.tenant_id, purchase_id)
    age = datetime.now(timezone.utc) - purchase.created_at
    stuck = purchase.status == "PENDING" and age.total_seconds() > STUCK_AFTER_SECONDS
    if purchase.status != "UNKNOWN" and not stuck:
        raise HTTPException(status_code=400, detail="Nur ein unklarer Kauf kann freigegeben werden.")
    purchase.status = "FAILED"
    purchase.error = "Vom Verkäufer als nicht abgebucht bestätigt."
    db.commit()
    return _purchase_out(purchase)


@router.get("/purchases/{purchase_id}/label")
def get_label(purchase_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    purchase = _own_purchase(db, current_user.tenant_id, purchase_id)
    if purchase.label_pdf is None:
        raise HTTPException(status_code=404, detail="Label not found")
    order = db.get(Order, purchase.order_id) if purchase.order_id else None
    label = purchase.label_pdf
    if order is not None:
        try:
            label = _label(db, purchase, order)
        except LabelNotPrintable:
            pass  # the seller was told; the stamp alone, to write the address by hand
    content = _for_paper(label, _account(db, current_user.tenant_id), _note_for_order(order))
    return Response(content=content, media_type="application/pdf", headers={
        "Content-Disposition": 'attachment; filename="internetmarke.pdf"', "Cache-Control": "no-store"})


@router.post("/purchases/{purchase_id}/keep")
def keep_for_next_order(purchase_id: uuid.UUID,
                        current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The seller confirms the letter of a cancelled or refunded order was never sent: its stamp (bought
    without an address) is kept and used for the next order with the same postage instead of buying
    one. Nothing is sent to Deutsche Post. The printed label of the first order must be thrown away."""
    purchase = _own_purchase(db, current_user.tenant_id, purchase_id)
    order = db.get(Order, purchase.order_id) if purchase.order_id else None
    problem = _keep_problem(purchase, order)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    _keep(db, purchase, order)
    db.commit()
    return _purchase_out(purchase)


def _keep(db: Session, purchase: InternetmarkePurchase, order: Order) -> None:
    """Takes the stamp off the order and keeps it for the next one (no commit)."""
    # A print job still waiting for this order must not print the stamp a second time.
    db.query(PrintJob).filter(PrintJob.order_id == order.id, PrintJob.status == "pending").update(
        {PrintJob.status: "failed", PrintJob.error_message: "Marke aufgehoben", PrintJob.label_pdf_data: None},
        synchronize_session=False)
    purchase.previous_order_id = order.id
    purchase.order_id = None
    purchase.spare_since = datetime.now(timezone.utc)
    purchase.awaiting_print_since = None  # the catch-up printing must not print it for the old order


def stamp_of(db: Session, order: Order) -> InternetmarkePurchase | None:
    """The stamp bought for this order, if any."""
    return (db.query(InternetmarkePurchase)
            .filter(InternetmarkePurchase.order_id == order.id, InternetmarkePurchase.status == "BOUGHT")
            .order_by(InternetmarkePurchase.created_at.desc()).first())


def keep_stamp_of_cancelled_order(db: Session, order: Order) -> dict:
    """After an order was cancelled: keeps its stamp for the next order when that is possible (no commit).
    {"stamp": False} without a stamp, else {"stamp": True, "kept": bool, "problem": str|None, "price_cents": int}."""
    purchase = stamp_of(db, order)
    if purchase is None:
        return {"stamp": False, "kept": False, "problem": None}
    problem = _keep_problem(purchase, order)
    if problem is None:
        _keep(db, purchase, order)
    else:
        purchase.awaiting_print_since = None  # never print it for a cancelled order
    return {"stamp": True, "kept": problem is None, "problem": problem, "price_cents": purchase.price_cents}


@router.post("/purchases/{purchase_id}/unkeep")
def undo_keep(purchase_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Undo: the kept stamp goes back to the order it was bought for (for example, the letter was sent after all)."""
    purchase = _own_purchase(db, current_user.tenant_id, purchase_id)
    if purchase.spare_since is None:
        raise HTTPException(status_code=400, detail="Diese Marke ist nicht aufgehoben.")
    previous = db.get(Order, purchase.previous_order_id) if purchase.previous_order_id else None
    if previous is None or previous.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=400, detail="Die ursprüngliche Bestellung gibt es nicht mehr.")
    purchase.order_id = previous.id
    purchase.spare_since = None
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Die ursprüngliche Bestellung hat inzwischen eine andere Marke.")
    return _purchase_out(purchase)
