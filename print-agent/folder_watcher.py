"""
Optional "hot folder" feature: watches a folder the seller already downloads
their shipping label PDFs into (from eBay/the carrier's own site - there is
no API access to fetch that PDF ourselves) and prints anything new that
shows up there automatically, with no dialogs. This is what removes the
manual "open the file, pick the printer, rotate it, resize it, print" ritual
entirely - the seller's only remaining step is the same download click they
already do today.

Two modes, chosen by whether file name patterns are set:

* No patterns: a folder used only for labels. Every PDF in it is printed and
  then moved to Gedruckt/ or Fehler/.
* With patterns (e.g. "eBay label*.pdf"): the browser's normal download
  folder. Only matching names are printed, only files that appear while the
  agent is running (never the old ones already lying there), and nothing is
  moved, because the folder isn't ours. A matching name is not enough there:
  the PDF must also say it was made by a known shipping label tool.

Deliberately a simple polling loop rather than a filesystem-events library
(e.g. watchdog) - one more dependency for a folder that gets maybe a few
new files a day isn't worth it, and polling is trivial to reason about.
"""

import fnmatch
import os
import tempfile
import threading
import time

from pypdf import PdfReader

from label_fit import DEFAULT_PAPER_MM, fit_label_to_paper
from printing import print_pdf

POLL_INTERVAL_SECONDS = 3
STABLE_CHECKS_REQUIRED = 2  # a file's size must be unchanged this many checks running before we treat it as fully downloaded
PRINTED_SUBFOLDER = "Gedruckt"
FAILED_SUBFOLDER = "Fehler"
# The PDF "Creator" field of the shipping labels seen so far. A new label
# source is added here after checking one of its real files.
LABEL_CREATORS = ("eBay Bulk Labels", "Deutsche Post AG")


def is_known_label(path: str) -> bool:
    """False for anything else, including a PDF whose details can't be read."""
    try:
        metadata = PdfReader(path).metadata
        creator = metadata.creator if metadata else None
    except Exception:  # noqa: BLE001 - unreadable means "not proven to be a label"
        return False
    return str(creator or "").strip() in LABEL_CREATORS


def split_list(value: str | None) -> list[str]:
    """"a; b" -> ["a", "b"]. Used for both the folder and the pattern setting."""
    return [part.strip() for part in (value or "").split(";") if part.strip()]


class FolderWatcher:
    def __init__(
        self, folder: str, printer_name: str, rotation_degrees: int, on_status,
        paper_mm=DEFAULT_PAPER_MM, patterns: str = "", on_result=None,
    ):
        self.folder = folder
        self.patterns = [pattern.lower() for pattern in split_list(patterns)]
        self.on_result = on_result
        # Pattern mode only: names that must not be printed (again). None until
        # the first successful listing, which records what is already there.
        self._seen: set[str] | None = None
        self.printer_name = printer_name
        self.rotation_degrees = rotation_degrees
        self.on_status = on_status
        self.paper_mm = paper_mm
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._pending_sizes: dict[str, tuple[int, int]] = {}  # filename -> (size, stable_count)

    def start(self) -> None:
        if self.patterns:
            # Record the old files right away, so a download in the first
            # seconds after starting is not mistaken for an old one.
            self._scan_once()
        else:
            os.makedirs(os.path.join(self.folder, PRINTED_SUBFOLDER), exist_ok=True)
            os.makedirs(os.path.join(self.folder, FAILED_SUBFOLDER), exist_ok=True)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._scan_once()
            except Exception as exc:  # noqa: BLE001 - one bad scan must never kill the watcher
                self.on_status(f"Ordner-Überwachung: Fehler ({exc})")
            self._stop_event.wait(POLL_INTERVAL_SECONDS)

    def _scan_once(self) -> None:
        try:
            entries = [
                f for f in os.listdir(self.folder)
                if f.lower().endswith(".pdf") and self._matches(f)
                and os.path.isfile(os.path.join(self.folder, f))
            ]
        except OSError:
            self.on_status(f"Ordner nicht erreichbar: {self.folder}")
            return

        current_names = set(entries)
        if self.patterns:
            if self._seen is None:
                self._seen = current_names
                return
            # A name that was deleted and downloaded again counts as new.
            self._seen &= current_names
            entries = [name for name in entries if name not in self._seen]
        for stale_name in list(self._pending_sizes):
            if stale_name not in current_names:
                del self._pending_sizes[stale_name]

        for name in entries:
            full_path = os.path.join(self.folder, name)
            try:
                size = os.path.getsize(full_path)
            except OSError:
                continue  # file disappeared/still being created between listdir() and getsize()

            prev_size, stable_count = self._pending_sizes.get(name, (None, 0))
            if size == prev_size:
                stable_count += 1
            else:
                stable_count = 0
            self._pending_sizes[name] = (size, stable_count)

            # Firefox creates the empty final file first and fills it later.
            if stable_count >= STABLE_CHECKS_REQUIRED and size > 0:
                del self._pending_sizes[name]
                if self.patterns:
                    # Marked before printing: a failure must not print in a loop.
                    self._seen.add(name)
                self._handle_new_label(full_path, name)

    def _matches(self, name: str) -> bool:
        if not self.patterns:
            return True
        return any(fnmatch.fnmatchcase(name.lower(), pattern) for pattern in self.patterns)

    def _handle_new_label(self, full_path: str, name: str) -> None:
        # Only in the download folder: a labels-only folder is trusted as it is.
        if self.patterns and not is_known_label(full_path):
            self.on_status(f"Nicht gedruckt (kein bekanntes Versandetikett): {name}")
            self._report(f"NICHT gedruckt, kein bekanntes Versandetikett: {name}")
            return
        self.on_status(f"Drucke Etikett: {name}")
        fitted_path = None
        try:
            fd, fitted_path = tempfile.mkstemp(suffix=".pdf", prefix="express_print_")
            os.close(fd)
            fit_label_to_paper(full_path, fitted_path, self.paper_mm)
            print_pdf(fitted_path, self.printer_name, self.rotation_degrees, fit_to_page=True, paper_mm=self.paper_mm)
            self._move_to(full_path, name, PRINTED_SUBFOLDER)
            self.on_status("Verbunden - überwacht Download-Ordner.")
            self._report(f"Etikett an den Drucker gesendet: {name}")
        except Exception as exc:  # noqa: BLE001 - a bad PDF must not stop watching the rest
            self._move_to(full_path, name, FAILED_SUBFOLDER)
            self.on_status(f"Etikett-Druck fehlgeschlagen: {exc}")
            self._report(f"Etikett NICHT gedruckt: {name} ({exc})")
        finally:
            if fitted_path and os.path.exists(fitted_path):
                os.remove(fitted_path)

    def _report(self, message: str) -> None:
        if self.on_result:
            self.on_result(message)

    def _move_to(self, full_path: str, name: str, subfolder: str) -> None:
        if self.patterns:
            return
        destination = os.path.join(self.folder, subfolder, name)
        if os.path.exists(destination):
            base, ext = os.path.splitext(name)
            destination = os.path.join(self.folder, subfolder, f"{base}_{int(time.time())}{ext}")
        try:
            os.replace(full_path, destination)
        except OSError:
            pass  # best-effort tidy-up; leaving the file in place is harmless
