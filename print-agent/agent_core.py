"""
Talks to the NettoDesk backend: polls for the next pending print job,
downloads its label PDF, prints it, and reports back whether it succeeded.

Mirrors the server-side contract in app/routers/print_agents.py and
app/routers/print_jobs.py: GET /print-agents/{id}/next-job (204 = nothing to
do) and PATCH /print-jobs/{id}/status ("printed" or "failed").

The status report is not best-effort any more. Before a label goes to the
printer, the job is written to a small outbox file next to the config;
after printing, the outcome replaces it there and is only deleted once
the server has acknowledged it (2xx). A lost connection, a sleep, or a
crash therefore cannot silently lose the report: the next poll - or the
next program start - sends it again before fetching new work, and the
label is never printed twice just because its report got lost. If the
program died while a label was printing (outbox entry without an
outcome), the job is reported as failed with an honest "please check the
printer" message instead of being quietly reprinted or claimed printed.
"""

import json
import os
import tempfile
import threading
import time

import requests

from config import API_BASE_URL, CONFIG_DIR
from logbook import log
from printing import download_to_temp, print_pdf
from version import VERSION

POLL_INTERVAL_SECONDS = 7  # matches the cadence assumed in the backend's docstrings
ALIVE_LOG_SECONDS = 3600  # one "still running" line an hour shows in the log when a stop happened
REPORT_ATTEMPTS = 3
REPORT_BACKOFF_SECONDS = (2, 5)
DOWNLOAD_ATTEMPTS = 3

OUTBOX_PATH = os.path.join(CONFIG_DIR, "status-outbox.json")
UNCERTAIN_MESSAGE = (
    "Das Druckprogramm wurde beendet, während dieses Etikett gedruckt wurde. "
    "Bitte am Drucker prüfen, ob es gedruckt wurde, und es sonst erneut drucken."
)


def _save_outbox(entry: dict) -> None:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=CONFIG_DIR, prefix="outbox-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(entry, f)
        os.replace(tmp_path, OUTBOX_PATH)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _load_outbox() -> dict | None:
    try:
        with open(OUTBOX_PATH, "r", encoding="utf-8") as f:
            entry = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return entry if isinstance(entry, dict) and entry.get("job_id") else None


def _clear_outbox() -> None:
    try:
        os.remove(OUTBOX_PATH)
    except FileNotFoundError:
        pass


class PrintAgentWorker:
    """
    Runs the poll loop on a background thread. `on_status` is called with a
    short human-readable string whenever something worth showing changes
    (used to update the tray icon's tooltip) - it must be safe to call from
    a non-main thread.
    """

    def __init__(self, config: dict, on_status):
        self.agent_id = config["agent_id"]
        self.api_key = config["api_key"]
        self.printer_name = config["printer_name"]
        self.paper_mm = (config.get("paper_width_mm", 100), config.get("paper_height_mm", 150))
        self.on_status = on_status
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}", "X-Agent-Version": VERSION}

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _run(self) -> None:
        log.info("Abfrage gestartet (Drucker: %s)", self.printer_name)
        polls, last_alive = 0, time.monotonic()
        failures = 0
        while not self._stop_event.is_set():
            try:
                self._poll_once()
                failures = 0
            except requests.RequestException as exc:
                # Never silent: the log says when the connection broke and
                # when it came back, and the wait grows instead of hammering
                # a server that is down or restarting.
                failures += 1
                log.warning("Server nicht erreichbar (%s) - Versuch %s", exc, failures)
                self.on_status("Server nicht erreichbar - warte...")
            except Exception as exc:  # noqa: BLE001 - a single bad job must never kill the loop
                failures += 1
                log.exception("Fehler bei der Abfrage")
                self.on_status(f"Fehler: {exc}")
            polls += 1
            if time.monotonic() - last_alive >= ALIVE_LOG_SECONDS:
                log.info("Läuft - %s Abfragen in der letzten Stunde", polls)
                polls, last_alive = 0, time.monotonic()
            wait = POLL_INTERVAL_SECONDS if not failures else min(60, POLL_INTERVAL_SECONDS * 2 ** min(failures, 3))
            self._stop_event.wait(wait)
        log.info("Abfrage beendet")

    def _poll_once(self) -> None:
        # A report the server has not acknowledged yet goes first; fetching
        # a new job before that could overwrite the outbox entry.
        if not self._flush_outbox():
            self.on_status("Statusmeldung wartet auf den Server...")
            return

        response = requests.get(
            f"{API_BASE_URL}/print-agents/{self.agent_id}/next-job",
            headers=self._headers(),
            timeout=15,
        )

        if response.status_code == 401:
            self.on_status("API-Key ungültig - bitte neu einrichten.")
            return
        if response.status_code == 403:
            self.on_status("Dieser Print-Agent wurde deaktiviert.")
            return
        if response.status_code == 204:
            self.on_status("Verbunden - wartet auf Aufträge.")
            return

        response.raise_for_status()
        job = response.json()
        self.on_status("Drucke Etikett...")
        self._handle_job(job)

    def _download_label(self, url: str) -> str:
        last_error: Exception | None = None
        for attempt in range(DOWNLOAD_ATTEMPTS):
            try:
                response = requests.get(url, timeout=30)
                response.raise_for_status()
                return download_to_temp(response.content)
            except requests.RequestException as exc:
                last_error = exc
                if attempt < DOWNLOAD_ATTEMPTS - 1:
                    self._stop_event.wait(REPORT_BACKOFF_SECONDS[min(attempt, len(REPORT_BACKOFF_SECONDS) - 1)])
        raise RuntimeError(f"Etikett konnte nicht geladen werden: {last_error}")

    def _handle_job(self, job: dict) -> None:
        job_id = job["id"]
        log.info("Druckauftrag %s empfangen", job_id)
        try:
            pdf_path = self._download_label(job["label_pdf_url"])
            # Intent first: if the program dies during the print, the next
            # start finds this entry and reports the job as uncertain
            # instead of printing the label a second time.
            _save_outbox({"job_id": job_id, "status": None, "error_message": None})
            print_pdf(pdf_path, self.printer_name, job.get("rotation_degrees", 0), paper_mm=self.paper_mm)
        except Exception as exc:  # noqa: BLE001 - report every failure back to the dashboard
            log.exception("Druckauftrag %s fehlgeschlagen", job_id)
            _save_outbox({"job_id": job_id, "status": "failed", "error_message": str(exc)})
            self._flush_outbox()
            self.on_status(f"Druckfehler: {exc}")
            return
        _save_outbox({"job_id": job_id, "status": "printed", "error_message": None})
        if self._flush_outbox():
            log.info("Druckauftrag %s gedruckt", job_id)
            self.on_status("Verbunden - wartet auf Aufträge.")
        else:
            log.warning("Druckauftrag %s gedruckt, Status noch nicht bestätigt", job_id)
            self.on_status("Etikett gedruckt - Statusmeldung wartet auf den Server...")

    def _flush_outbox(self) -> bool:
        """Sends the pending status report. True when nothing is left unacknowledged."""
        entry = _load_outbox()
        if entry is None:
            return True
        status = entry.get("status")
        error_message = entry.get("error_message")
        if status not in ("printed", "failed"):
            status, error_message = "failed", UNCERTAIN_MESSAGE
        if self._report_status(entry["job_id"], status, error_message):
            _clear_outbox()
            return True
        return False

    def _report_status(self, job_id: str, status: str, error_message: str | None = None) -> bool:
        """True only when the server acknowledged the report (2xx)."""
        for attempt in range(REPORT_ATTEMPTS):
            try:
                response = requests.patch(
                    f"{API_BASE_URL}/print-jobs/{job_id}/status",
                    headers={**self._headers(), "Content-Type": "application/json"},
                    json={"status": status, "error_message": error_message},
                    timeout=15,
                )
                if 200 <= response.status_code < 300:
                    return True
                log.warning(
                    "Status %s für Druckauftrag %s vom Server abgelehnt (%s)",
                    status, job_id, response.status_code,
                )
                if response.status_code in (400, 404):
                    # The server will never accept this report (unknown job
                    # or bad status); keeping it would block every new job.
                    return True
            except requests.RequestException:
                log.warning("Status %s für Druckauftrag %s nicht gemeldet", status, job_id)
            if attempt < REPORT_ATTEMPTS - 1:
                self._stop_event.wait(REPORT_BACKOFF_SECONDS[min(attempt, len(REPORT_BACKOFF_SECONDS) - 1)])
        return False
