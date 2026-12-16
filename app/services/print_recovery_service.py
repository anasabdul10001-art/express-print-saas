"""
Gives a print job out again when it was handed over but never reached the printer.

That happens if the answer gets lost on the way, the program ends at that moment, or (print program
up to 1.2.1) the settings window checks the connection and drops the job it was given. The program
always loads the label file before it prints, so a job whose file was never loaded is certainly not on
paper. A job whose file was loaded is never given out again: it may have been printed.
"""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.print_agent import PrintAgent
from app.models.print_job import PrintJob
from app.services import order_money

log = logging.getLogger(__name__)

# The program loads the file right after it gets the job; its request gives up after 15 seconds.
WAIT_SECONDS = 60
# Like stamps bought while the program was off: an older label is left for the button on the orders page.
MAX_AGE_HOURS = 48


def _no_longer_wanted(db: Session, job: PrintJob) -> bool:
    """The order is done, or the seller has pressed "print" again in the meantime."""
    if job.order_id is None:
        return False
    order = db.get(Order, job.order_id)
    if order is None or order.status in ("printed", "shipped", "canceled") or order_money.fully_refunded(order):
        return True
    return db.query(PrintJob.id).filter(
        PrintJob.order_id == job.order_id, PrintJob.id != job.id,
        PrintJob.created_at > job.created_at).first() is not None


def return_lost_jobs(db: Session, agent: PrintAgent) -> bool:
    """Called when the program asks for work. True if a job was given out so recently that it is too
    early to tell. Never raises: the program's poll must keep working."""
    try:
        now = datetime.now(timezone.utc)
        taken = (db.query(PrintJob)
                 .filter(PrintJob.print_agent_id == agent.id, PrintJob.status == "processing",
                         PrintJob.taken_at >= now - timedelta(hours=MAX_AGE_HOURS),
                         PrintJob.label_fetched_at.is_(None), PrintJob.label_pdf_data.isnot(None))
                 .with_for_update(skip_locked=True).all())
        undecided = False
        for job in taken:
            if job.taken_at > now - timedelta(seconds=WAIT_SECONDS):
                undecided = True
            elif _no_longer_wanted(db, job):
                job.status, job.error_message = "failed", "Nicht gedruckt (nicht mehr nötig)"
            else:
                job.status, job.taken_at = "pending", None
                log.warning("print job %s never reached the printer, giving it out again", job.id)
        db.commit()
        return undecided
    except Exception:  # noqa: BLE001
        db.rollback()
        log.exception("lost print jobs of agent %s not checked", agent.id)
        return True
