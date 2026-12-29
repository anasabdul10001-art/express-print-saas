"""Automatic printing must never fail silently - for any seller.

A problem is worked out on demand from the data itself (like the bell
alerts), so it opens by itself and closes by itself the moment printing
works again; nothing stored can go stale or duplicate. The one stored
field is when the seller was last pushed about the current problem, so
the phone buzzes once per problem (and once a day while it stays open),
never every five minutes.

What counts as a problem, in automatic mode only (manual sellers print
when they choose):
  - an imported order still unprinted STUCK_MINUTES after it arrived
    (the catch-up sweep runs every 5 minutes, so three sweeps had their
    chance; a healthy order is bought and printed within a minute), or
  - its automatic stamp purchase already failed with a stored reason, or
  - its print job failed and no later job printed it.
The reason shown is the stored failure if there is one, else a silent
print program (nothing heard for AGENT_SILENT_MINUTES while orders wait),
else simply that it is still waiting.

Surfaces: the bell (alerts_service), a web push to the seller's devices
(background loop), and the platform owner's admin list
(GET /admin/print-problems) - merchant, waiting count, oldest order,
reason, last agent contact; no buyer data.
"""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from app.models.internetmarke import InternetmarkeAccount
from app.models.order import Order
from app.models.print_agent import PrintAgent
from app.models.print_job import PrintJob
from app.models.tenant import Tenant
from app.models.user import User
from app.services import agent_idle_cache, order_money, push_service

log = logging.getLogger("print_problems")

STUCK_MINUTES = 15        # three catch-up sweeps had their chance by then
AGENT_SILENT_MINUTES = 15  # the program polls every few seconds when it runs
LOOK_BACK_DAYS = 7         # older unprinted orders are history handled by hand
REMIND_AFTER = timedelta(hours=24)


# Every failure is one of two kinds, and the seller always knows which:
#  - "merchant": his to fix, with one clear step (balance empty, print
#    program off, printer off, stamp choice needed). After that step the
#    system continues by itself.
#  - "platform": ours or unknown. The seller is told honestly that it is
#    on our side and being handled, never left with a bare "error"; the
#    technical detail goes to the platform owner's admin list, and the
#    catch-up sweep keeps retrying where that is safe (no double buy/print).
MERCHANT_PATTERNS = (
    ("Guthaben reicht nicht", "Portokasse-Guthaben reicht nicht.",
     "Bitte die Portokasse aufladen – danach kauft und druckt NettoDesk von selbst weiter."),
    ("kein passendes Porto", "Für diese Bestellung ist kein Porto festgelegt.",
     "Bitte bei der Bestellung einmal das Porto wählen – danach läuft es von selbst weiter."),
    ("kein Porto", "Für diese Bestellung ist kein Porto festgelegt.",
     "Bitte bei der Bestellung einmal das Porto wählen – danach läuft es von selbst weiter."),
    ("Porto selbst wählen", "Für diese Bestellung ist kein Porto festgelegt.",
     "Bitte bei der Bestellung einmal das Porto wählen – danach läuft es von selbst weiter."),
    ("ohne Produkt", "Die Bestellung enthält eine Position ohne Produkt.",
     "Bitte die Bestellung prüfen und das Produkt zuordnen – danach läuft es von selbst weiter."),
    ("Lieferadresse", "Für diese Bestellung fehlt eine vollständige Lieferadresse.",
     "Bitte die Adresse bei der Bestellung ergänzen – danach läuft es von selbst weiter."),
    ("Druckformat wählen", "Es ist noch kein Druckformat gewählt.",
     "Bitte in den Einstellungen ein Druckformat wählen – danach läuft es von selbst weiter."),
    ("Portokasse in den Einstellungen verbinden", "Die Portokasse ist nicht verbunden.",
     "Bitte die Portokasse in den Einstellungen verbinden – danach läuft es von selbst weiter."),
    ("Zu lange gewartet", "Die Marke wartet schon zu lange.",
     "Bitte die Marke bei der Bestellung einmal von Hand kaufen."),
    ("Drucker", "Der Drucker meldet ein Problem.",
     "Bitte Drucker einschalten, Papier prüfen und den Drucker im Druckprogramm auswählen – "
     "danach druckt NettoDesk von selbst weiter."),
)
PLATFORM_REASON = "Das ist ein Problem auf unserer Seite."
PLATFORM_HINT = ("Wir kümmern uns darum und versuchen es automatisch erneut – "
                 "du musst nichts tun.")


def classify(technical: str | None) -> tuple[str, str, str]:
    """(category, reason for the seller, one clear step). Anything not
    clearly the seller's to fix is ours - never a bare unknown error."""
    text = technical or ""
    for needle, reason, hint in MERCHANT_PATTERNS:
        if needle in text:
            return "merchant", reason, hint
    return "platform", PLATFORM_REASON, PLATFORM_HINT


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _agent_last_seen(db: Session, tenant_id) -> datetime | None:
    seen = []
    for agent in db.query(PrintAgent).filter(PrintAgent.tenant_id == tenant_id,
                                             PrintAgent.status != "disabled").all():
        for value in (agent.last_seen_at, agent_idle_cache.last_polled_at(agent.id)):
            if value is not None:
                seen.append(_aware(value))
    return max(seen) if seen else None


def _waiting_orders(db: Session, tenant_id, now: datetime) -> list[Order]:
    """Imported orders automatic printing should have finished by now."""
    printed_job = select(PrintJob.id).where(PrintJob.order_id == Order.id,
                                            PrintJob.status == "printed").exists()
    rows = (db.query(Order).filter(
        Order.tenant_id == tenant_id,
        Order.status.in_(("new", "ready_to_print")),
        # Imported orders are the automatic path; an order the automation
        # already tried (waiting mark / stored reason) counts either way.
        or_(Order.ebay_account_id.isnot(None),
            Order.postage_waiting_since.isnot(None),
            Order.postage_auto_error.isnot(None)),
        Order.created_at >= now - timedelta(days=LOOK_BACK_DAYS),
        ~printed_job,
    ).order_by(Order.created_at.asc()).all())
    stuck_before = now - timedelta(minutes=STUCK_MINUTES)
    waiting = []
    for order in rows:
        if order_money.fully_refunded(order):
            continue
        arrived = _aware(order.created_at)
        if (arrived <= stuck_before or order.postage_auto_error
                or (order.postage_waiting_since
                    and _aware(order.postage_waiting_since) <= stuck_before)):
            waiting.append(order)
    return waiting


def _failed_jobs(db: Session, tenant_id, now: datetime) -> list[PrintJob]:
    """Print jobs that failed recently and whose order never printed after."""
    rows = (db.query(PrintJob).join(Order, Order.id == PrintJob.order_id).filter(
        PrintJob.tenant_id == tenant_id,
        PrintJob.status == "failed",
        PrintJob.created_at >= now - timedelta(days=LOOK_BACK_DAYS),
        Order.status.in_(("new", "ready_to_print")),
    ).order_by(PrintJob.created_at.asc()).all())
    done = {row[0] for row in db.query(PrintJob.order_id).filter(
        PrintJob.tenant_id == tenant_id, PrintJob.status == "printed").all()}
    return [job for job in rows if job.order_id not in done]


def problem_for_tenant(db: Session, tenant_id, now: datetime | None = None) -> dict | None:
    """The tenant's open automatic-printing problem, or None when all is well."""
    now = now or datetime.now(timezone.utc)
    account = db.query(InternetmarkeAccount).filter(
        InternetmarkeAccount.tenant_id == tenant_id).first()
    if account is None or account.print_mode != "auto":
        return None
    waiting = _waiting_orders(db, tenant_id, now)
    failed = _failed_jobs(db, tenant_id, now)
    if not waiting and not failed:
        return None

    last_seen = _agent_last_seen(db, tenant_id)
    agent_silent = last_seen is None or now - last_seen > timedelta(minutes=AGENT_SILENT_MINUTES)
    stored = next((o.postage_auto_error for o in waiting if o.postage_auto_error), None)
    job_error = next((j.error_message for j in failed if j.error_message), None)
    if stored:
        category, reason, hint = classify(stored)
        technical = stored
    elif agent_silent:
        category = "merchant"
        reason = "Das Druckprogramm ist nicht verbunden."
        hint = "Bitte das NettoDesk-Druckprogramm auf dem Computer starten – dann druckt es von selbst weiter."
        technical = f"Kein Agent-Kontakt seit {last_seen.isoformat() if last_seen else 'nie'}."
    elif job_error:
        category, reason, hint = classify(job_error)
        technical = job_error
    else:
        # Waiting with no stored reason and the program connected: we do not
        # know why, so it is ours to diagnose, not the seller's to guess.
        category, reason, hint = "platform", PLATFORM_REASON, PLATFORM_HINT
        technical = "Bestellung wartet ohne gespeicherten Grund, Druckprogramm verbunden."

    oldest = waiting[0] if waiting else None
    since_candidates = [t for t in (
        _aware(oldest.created_at) + timedelta(minutes=STUCK_MINUTES) if oldest else None,
        _aware(failed[0].created_at) if failed else None,
    ) if t is not None]
    return {
        "tenant_id": str(tenant_id),
        "waiting_count": len(waiting),
        "failed_jobs": len(failed),
        "oldest_order_ref": oldest.external_order_ref if oldest else None,
        "oldest_order_id": str(oldest.id) if oldest else None,
        "oldest_since": _aware(oldest.created_at).isoformat() if oldest else None,
        "order_ids": [str(o.id) for o in waiting],
        "order_refs": [o.external_order_ref or "Bestellung" for o in waiting],
        "category": category,
        "reason": reason,
        "hint": hint,
        "technical_reason": technical,
        "agent_last_seen_at": last_seen.isoformat() if last_seen else None,
        "agent_silent": agent_silent,
        "since": min(since_candidates).isoformat() if since_candidates else now.isoformat(),
    }


def all_problems(db: Session, now: datetime | None = None) -> list[dict]:
    """Every merchant with an open problem right now, for the platform owner.
    Merchant name and owner e-mail so he can reach them; no buyer data."""
    now = now or datetime.now(timezone.utc)
    tenant_ids = [tid for (tid,) in db.query(InternetmarkeAccount.tenant_id).filter(
        InternetmarkeAccount.print_mode == "auto").all()]
    problems = []
    for tenant_id in tenant_ids:
        problem = problem_for_tenant(db, tenant_id, now)
        if problem is None:
            continue
        tenant = db.get(Tenant, tenant_id)
        owner = (db.query(User).filter(User.tenant_id == tenant_id, User.is_active.is_(True))
                 .order_by((User.role != "owner"), User.created_at).first())
        problem["company_name"] = tenant.company_name if tenant else None
        problem["owner_email"] = owner.email if owner else None
        problems.append(problem)
    return sorted(problems, key=lambda p: p["since"])


def notify_due(db: Session, now: datetime | None = None) -> list[dict]:
    """Background tick: push each seller once when a problem opens (then once
    a day while it stays open), and forget the mark when it closes, so the
    next problem buzzes again. The claim is one conditional UPDATE, so two
    app instances never push the same problem twice."""
    now = now or datetime.now(timezone.utc)
    results = []
    tenant_ids = [tid for (tid,) in db.query(InternetmarkeAccount.tenant_id).filter(
        InternetmarkeAccount.print_mode == "auto").all()]
    for tenant_id in tenant_ids:
        try:
            problem = problem_for_tenant(db, tenant_id, now)
        except Exception as exc:  # noqa: BLE001 - one tenant must not stop the others
            db.rollback()
            log.warning("print problem check for %s failed: %s", tenant_id, exc)
            continue
        if problem is None:
            db.execute(update(Tenant).where(
                Tenant.id == tenant_id, Tenant.print_problem_notified_at.isnot(None)
            ).values(print_problem_notified_at=None))
            db.commit()
            continue
        claimed = db.execute(update(Tenant).where(
            Tenant.id == tenant_id,
            or_(Tenant.print_problem_notified_at.is_(None),
                Tenant.print_problem_notified_at < now - REMIND_AFTER),
        ).values(print_problem_notified_at=now)).rowcount
        db.commit()
        if not claimed:
            continue  # already told about this problem (or another instance did)
        count = problem["waiting_count"] + problem["failed_jobs"]
        body = (f"{count} Bestellung(en) warten auf den automatischen Druck. {problem['hint']}")
        sent = push_service.notify_tenant(
            db, tenant_id, "NettoDesk: Automatischer Druck hängt", body,
            "/app/orders.html", "print-problem")
        if not sent:
            # No device accepted it (none subscribed yet): release the claim
            # so the next tick tries again instead of marking it told.
            db.execute(update(Tenant).where(
                Tenant.id == tenant_id, Tenant.print_problem_notified_at == now
            ).values(print_problem_notified_at=None))
            db.commit()
        results.append({"tenant": str(tenant_id), "sent": sent})
    return results
