r"""
A small log file for the print program: %APPDATA%\ExpressPrintAgent\agent.log.

The program runs with no window, so without this a crash or an unexpected exit
leaves no trace at all. The log records when it starts and ends (and why), every
change of the status shown in the tray, every printed or failed label, an
"alive" line every hour, and any error that would otherwise vanish - Python
errors on any thread and hard crashes (agent-crash.log, via faulthandler).

Never stores the API key or label contents. Kept small: 3 files of 1 MB.
"""

import atexit
import faulthandler
import logging
import os
import sys
import threading
from logging.handlers import RotatingFileHandler

from config import CONFIG_DIR

LOG_PATH = os.path.join(CONFIG_DIR, "agent.log")
CRASH_LOG_PATH = os.path.join(CONFIG_DIR, "agent-crash.log")

log = logging.getLogger("nettodesk")
_crash_file = None  # kept open for faulthandler as long as the process lives


def setup_logging(version: str) -> None:
    """Safe to call more than once; a log that cannot be written never stops the program."""
    global _crash_file
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    log.propagate = False
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        handler = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(process)d] %(levelname)s %(message)s"))
        log.addHandler(handler)
    except OSError:
        log.addHandler(logging.NullHandler())
        return
    try:
        _crash_file = open(CRASH_LOG_PATH, "a", encoding="utf-8")
        faulthandler.enable(file=_crash_file, all_threads=True)
    except (OSError, RuntimeError):
        pass

    def on_uncaught(exc_type, exc, tb):
        log.critical("Unbehandelter Fehler - Programm endet", exc_info=(exc_type, exc, tb))

    def on_thread_uncaught(args):
        name = args.thread.name if args.thread else "?"
        log.error("Unbehandelter Fehler im Thread %s", name, exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = on_uncaught
    threading.excepthook = on_thread_uncaught
    atexit.register(lambda: log.info("Programm endet (normal)"))
    log.info("Start: Version %s, Argumente %s", version, " ".join(sys.argv[1:]) or "-")
