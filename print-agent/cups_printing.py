"""
Printer discovery and silent PDF printing on macOS, via CUPS.

macOS ships CUPS, so unlike Windows there is no bundled helper program:
`lpstat` lists the printers the Mac knows (USB, network, AirPrint - any
make), and `lp` hands a PDF to a named printer's queue with a paper size.
Nothing here knows or cares which brand the printer is; the seller picks
one of the installed printers in the setup window.

`lp` succeeding only means CUPS accepted the job, so we then watch the
queue (`lpstat -W not-completed` / `-W completed`) until CUPS reports the
job finished. Only then is the job reported as printed. If the printer is
paused, not accepting jobs, or the job does not finish in time, this
raises with a plain-language reason instead of claiming success. CUPS
"completed" still means "handed to the printer", not a paper sensor -
that remaining gap is documented in the README.

All CUPS output is parsed in English (LC_ALL=C), because lpstat localises
its messages with the system language.
"""

import os
import re
import subprocess
import time

from pypdf import PdfReader

MM_TO_PT = 72 / 25.4
# A label takes seconds. Two minutes covers a printer waking from sleep;
# longer than that means something is stuck and the seller should look.
JOB_WAIT_SECONDS = 120
JOB_POLL_SECONDS = 2

# Well-known sizes CUPS drivers always understand by name. Everything else
# (the usual 100x150 label and friends) goes as a custom size, which label
# printer drivers accept through CUPS' CustomPageSize support.
_NAMED_MEDIA = {(210, 297): "A4", (216, 279): "Letter", (148, 210): "A5"}


def _run(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    env = dict(os.environ, LC_ALL="C", LANG="C")
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)


def _output(args: list[str], timeout: int = 30) -> str:
    result = _run(args, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip() or f"{args[0]} fehlgeschlagen")
    return result.stdout


def list_printers() -> list[str]:
    """All printers macOS currently knows about (installed + networked)."""
    try:
        output = _output(["lpstat", "-p"])
    except (OSError, RuntimeError):
        return []
    names = []
    for line in output.splitlines():
        match = re.match(r"printer\s+(\S+)\s", line)
        if match:
            names.append(match.group(1))
    return sorted(names)


def get_default_printer() -> str | None:
    try:
        output = _output(["lpstat", "-d"])
    except (OSError, RuntimeError):
        return None
    match = re.search(r"system default destination:\s*(\S+)", output)
    return match.group(1) if match else None


def _printer_problem(printer_name: str) -> str | None:
    """A plain-language reason this printer cannot take a job right now, or None."""
    if printer_name not in list_printers():
        return (
            f"Drucker \"{printer_name}\" wurde auf diesem Mac nicht gefunden. "
            "Bitte in den Systemeinstellungen unter \"Drucker & Scanner\" prüfen "
            "und den Drucker in den Einstellungen des Agents neu auswählen."
        )
    try:
        state = _output(["lpstat", "-p", printer_name])
    except (OSError, RuntimeError):
        state = ""
    if "disabled" in state:
        return (
            f"Drucker \"{printer_name}\" ist angehalten. Bitte in den Systemeinstellungen "
            "unter \"Drucker & Scanner\" fortsetzen und erneut versuchen."
        )
    try:
        accepting = _output(["lpstat", "-a", printer_name])
    except (OSError, RuntimeError):
        accepting = ""
    if "not accepting" in accepting:
        return f"Drucker \"{printer_name}\" nimmt gerade keine Aufträge an. Bitte Drucker prüfen."
    return None


def media_name(paper_mm: tuple[float, float]) -> str:
    """CUPS media option value for a paper size in millimetres."""
    width, height = round(paper_mm[0]), round(paper_mm[1])
    return _NAMED_MEDIA.get((width, height), f"Custom.{width}x{height}mm")


def _pdf_paper_mm(pdf_path: str) -> tuple[float, float] | None:
    try:
        page = PdfReader(pdf_path).pages[0]
        box = page.mediabox
        return (float(box.width) / MM_TO_PT, float(box.height) / MM_TO_PT)
    except Exception:  # noqa: BLE001 - unknown size just means: no media option
        return None


def _job_ids(which: str, printer_name: str) -> set[str]:
    """CUPS job ids ("Printer-123") in the given queue view."""
    try:
        output = _output(["lpstat", "-W", which, "-o", printer_name])
    except (OSError, RuntimeError):
        return set()
    return {line.split()[0] for line in output.splitlines() if line.split()}


def _wait_for_job(job_id: str, printer_name: str, wait_seconds: float, poll_seconds: float) -> None:
    deadline = time.monotonic() + wait_seconds
    while True:
        if job_id in _job_ids("completed", printer_name):
            return
        pending = _job_ids("not-completed", printer_name)
        if job_id not in pending:
            # Gone from the queue without a completed record: CUPS job
            # history is switched off on some Macs, and a finished job then
            # simply disappears. A paused printer is checked separately
            # below, so disappearing here means it went through.
            problem = _printer_problem(printer_name)
            if problem:
                raise RuntimeError(problem)
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Der Druckauftrag ist nach {int(wait_seconds)} Sekunden noch nicht fertig. "
                "Bitte Drucker prüfen (eingeschaltet, Papier, Verbindung) - "
                "das Etikett wurde möglicherweise nicht gedruckt."
            )
        time.sleep(poll_seconds)


def print_pdf_cups(
    pdf_path: str,
    printer_name: str,
    fit_to_page: bool = False,
    paper_mm: tuple[float, float] | None = None,
    wait_seconds: float = JOB_WAIT_SECONDS,
    poll_seconds: float = JOB_POLL_SECONDS,
) -> None:
    """
    Prints a PDF to the given printer with no dialogs and waits until CUPS
    reports the job completed. Raises RuntimeError with a human-readable
    message on failure - the caller reports it to the dashboard.

    `paper_mm` is the seller's label size from the settings; without it the
    PDF's own page size is used, so a dashboard label prints at its real
    size instead of whatever the printer defaults to. `fit_to_page` scales
    the content onto that paper (hot-folder labels of unknown origin).
    """
    problem = _printer_problem(printer_name)
    if problem:
        raise RuntimeError(problem)

    size = paper_mm or _pdf_paper_mm(pdf_path)
    args = ["lp", "-d", printer_name, "-t", "NettoDesk Etikett"]
    if size:
        args += ["-o", f"media={media_name(size)}"]
    if fit_to_page:
        args += ["-o", "fit-to-page"]
    args.append(pdf_path)

    result = _run(args, timeout=60)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"Drucken fehlgeschlagen: {detail or 'unbekannter Fehler'}")
    match = re.search(r"request id is\s+(\S+)", result.stdout)
    if not match:
        # CUPS accepted it but named no job we could watch - say so instead
        # of claiming the label is on paper.
        raise RuntimeError(
            "Der Druckauftrag wurde angenommen, konnte aber nicht bestätigt werden. "
            "Bitte am Drucker prüfen, ob das Etikett gedruckt wurde."
        )
    _wait_for_job(match.group(1), printer_name, wait_seconds, poll_seconds)
