"""
Entry point for the NettoDesk Agent.

First run (no config yet): shows the setup wizard, then starts the tray app.
Every run after that: goes straight to the tray app with the saved config.

Built as a --windowed PyInstaller exe (see build.ps1), so there is no
console to print errors to - an unexpected crash here would otherwise just
silently vanish, which is confusing for a non-technical user. Any
unhandled exception is shown in a message box instead, and everything is
written to agent.log (logbook.py).

A normal start hands over to the keep-alive task (keepalive.py), which starts
the program again whenever it is not running.
"""

import ctypes
import sys
import time
import traceback

import keepalive
from autostart import enable_autostart
from config import load_config
from keepalive import KEEPALIVE_ARG
from logbook import log, setup_logging
from updater import UPDATED_FROM_ARG, delete_old_file_later
from version import VERSION

MUTEX_NAME = "NettoDeskAgent"
SYNCHRONIZE = 0x00100000


def _start(config: dict) -> None:
    enable_autostart()
    if keepalive.is_frozen() and KEEPALIVE_ARG not in sys.argv:
        # First setup ran in this process; the task is created now so it restarts the program
        # from the next Windows start on. Starting it twice is harmless: Windows ignores the
        # task's runs while this one holds the lock.
        keepalive.register_task()
    from tray_icon import run_tray_app

    run_tray_app(config)


def _kernel32():
    return ctypes.WinDLL("kernel32", use_last_error=True)


def _is_running() -> bool:
    """Whether a print program already runs, without taking the lock."""
    kernel32 = _kernel32()
    kernel32.OpenMutexW.restype = ctypes.c_void_p
    handle = kernel32.OpenMutexW(SYNCHRONIZE, False, MUTEX_NAME)
    if handle:
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        return True
    return False


def _already_running(wait_seconds: float = 0) -> bool:
    # Two copies watching the same folder would print every label twice.
    # After an update the old program is still closing, so the new one waits.
    kernel32 = _kernel32()
    deadline = time.monotonic() + wait_seconds
    while True:
        # The handle is deliberately never closed: it lives as long as the process.
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if ctypes.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
            return False
        kernel32.CloseHandle(handle)
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.5)


def _wait_until_stopped(wait_seconds: float) -> bool:
    deadline = time.monotonic() + wait_seconds
    while _is_running():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    return True


def main() -> None:
    setup_logging(VERSION)
    after_update = UPDATED_FROM_ARG in sys.argv
    from_task = KEEPALIVE_ARG in sys.argv

    if from_task:
        # Started by the keep-alive task: quietly do nothing unless the program is missing.
        if load_config() is None:
            log.info("Neustart-Aufgabe: noch nicht eingerichtet - nichts zu tun")
            return
        if _already_running():
            log.info("Neustart-Aufgabe: Programm läuft bereits")
            return
        log.warning("Neustart-Aufgabe: Programm lief nicht - wird gestartet")
    else:
        if after_update:
            if not _wait_until_stopped(60):
                log.info("Update: alte Version läuft noch - diese beendet sich")
                return
        elif _is_running():
            log.info("Zweiter Start ignoriert - Programm läuft bereits")
            import tkinter.messagebox as messagebox

            messagebox.showinfo("NettoDesk Agent", "Der Agent läuft bereits (Symbol unten rechts neben der Uhr).")
            return
        # Hand over to the keep-alive task, so Windows restarts the program if it ever ends.
        # The task's run deletes an update's leftover .old file itself.
        if keepalive.is_frozen() and load_config() is not None and keepalive.hand_over(_is_running):
            return
        if _already_running():
            log.info("Zweiter Start ignoriert - Programm läuft bereits")
            return

    delete_old_file_later()
    config = load_config()
    if config is None:
        from setup_wizard import run_setup_wizard

        run_setup_wizard(_start)
    else:
        _start(config)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.critical("Fehler beim Start", exc_info=True)
        if KEEPALIVE_ARG in sys.argv:
            sys.exit(1)  # no window from the background task; the log has it
        import tkinter.messagebox as messagebox

        messagebox.showerror("NettoDesk Agent - Fehler", traceback.format_exc())
        sys.exit(1)
