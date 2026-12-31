"""One background loop for the small recurring services: the morning alert e-mail
(alert_email_service.py), the automatic buyer feedback (feedback_service.py), the
replies to positive feedback (feedback_reply_service.py), the automatic acknowledgement of new buyer messages (auto_ack_service.py), the daily
data point of tracked search terms (market_snapshot_service.py), the open returns
and inquiries for the bell (ebay_return_service.py, ebay_inquiry_service.py),
the stamps waiting for a Portokasse top-up (routers/internetmarke.py - only
accounts with waiting stamps are asked at Deutsche Post) and the automatic
Amazon order sync (amazon_auto_sync_service.py - per account at most every
15 minutes, 429 backs off, ERROR accounts are never synced).
Off with BACKGROUND_JOBS_ENABLED=false (the tests run each service themselves)."""

import logging
import threading
import time

from app.config import settings
from app.database import SessionLocal
from app.services import alert_email_service, amazon_auto_sync_service, auto_ack_service, auto_invoice_service, email_print_service, ebay_inquiry_service, ebay_return_service, feedback_reply_service, feedback_service, market_snapshot_service, print_problems_service, push_service

log = logging.getLogger("background_jobs")
LOOP_SECONDS = 300  # buyers should get the acknowledgement quickly; the other jobs pace themselves


def _portokasse_balance(db) -> None:
    from app.routers import internetmarke  # late: the router itself imports a lot of the app
    internetmarke.run_balance_retries(db)


def run_once() -> None:
    # The Portokasse check runs first, so its timing after a restart is the
    # loop's own first tick (90 seconds after start, see start() below).
    for name, job in (("portokasse balance", _portokasse_balance),
                      ("alert e-mail", alert_email_service.run_due), ("feedback", feedback_service.run_due),
                      ("feedback replies", feedback_reply_service.run_due),
                      ("auto ack", auto_ack_service.run_due), ("market snapshot", market_snapshot_service.run_due),
                      ("returns", ebay_return_service.run_due), ("inquiries", ebay_inquiry_service.run_due),
                      ("push buyer messages", push_service.watch_buyer_messages),
                      ("print problems", print_problems_service.notify_due),
                      ("e-mail printing", email_print_service.run_due),
                      ("auto invoice", auto_invoice_service.run_due),
                      ("amazon auto sync", amazon_auto_sync_service.run_due)):
        try:
            with SessionLocal() as db:
                job(db)
        except Exception as exc:  # noqa: BLE001 - try again on the next tick
            log.warning("%s run failed: %s", name, exc)


def start() -> None:
    if not settings.background_jobs_enabled:
        return

    def loop():
        time.sleep(90)
        while True:
            run_once()
            time.sleep(LOOP_SECONDS)

    threading.Thread(target=loop, daemon=True, name="background-jobs").start()
