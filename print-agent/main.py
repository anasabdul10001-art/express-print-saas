"""
Entry point for the NettoDesk Agent (Windows and macOS).

First run (no config yet): shows the setup wizard, then starts the tray /
menu-bar app. Every run after that: goes straight to the tray app with
the saved config. `--setup` reopens the wizard (the macOS menu uses it,
because a second window cannot be opened from the menu-bar thread there).

Built as a windowed PyInstaller program (build.ps1 / build_macos.sh), so
there is no console to print errors to - an unexpected crash here would
otherwise just silently vanish, which is confusing for a non-technical
user. Any unhandled exception is shown in a message box instead, and
everything is written to agent.log (logbook.py).

Windows: a normal start hands over to the keep-alive task (keepalive.py),
which starts the program again whenever it is not running, and a named
mutex keeps two copies from printing every label twice.
macOS: a LaunchAgent starts the program at login (autostart.py), and an
flock() on a lock file in the config folder is the single-instance guard.
"""

import os
import sys
import time
import traceback

from autostart import disable_autostart, enable_autostart
from config import CONFIG_DIR, load_config
from logbook import log, setup_logging
from version import VERSION

IS_MACOS = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"
SETUP_ARG = "--setup"
SMOKE_TEST_ARG = "--smoke-test"

MUTEX_NAME = "NettoDeskAgent"
SYNCHRONIZE = 0x00100000

_lock_file = None  # macOS: kept open (and locked) as long as the process lives


def _start(config: dict) -> None:
    if config.get("autostart", True):
        enable_autostart()
    else:
        disable_autostart()
    if IS_WINDOWS:
        import keepalive

        if keepalive.is_frozen() and keepalive.KEEPALIVE_ARG not in sys.argv:
            # First setup ran in this process; the task is created now so it restarts the program
            # from the next Windows start on. Starting it twice is harmless: Windows ignores the
            # task's runs while this one holds the lock.
            keepalive.register_task()
    from tray_icon import run_tray_app

    run_tray_app(config)


def _show_message(title: str, text: str, error: bool = False) -> None:
    import tkinter.messagebox as messagebox

    (messagebox.showerror if error else messagebox.showinfo)(title, text)


# ---------------------------------------------------------------- macOS --

def _acquire_lock(wait_seconds: float = 0) -> bool:
    """Single-instance guard: an flock() the kernel drops when we exit."""
    global _lock_file
    import fcntl

    os.makedirs(CONFIG_DIR, exist_ok=True)
    handle = open(os.path.join(CONFIG_DIR, "agent.lock"), "a+")
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _lock_file = handle
            return True
        except OSError:
            if time.monotonic() >= deadline:
                handle.close()
                return False
            time.sleep(0.5)


def _main_macos() -> None:
    setup_requested = SETUP_ARG in sys.argv
    # After "Einstellungen ändern" the old copy is still closing, so the
    # new one waits a moment for the lock instead of giving up.
    if not _acquire_lock(wait_seconds=15 if setup_requested else 0):
        log.info("Zweiter Start ignoriert - Programm läuft bereits")
        _show_message("NettoDesk Agent", "Der Agent läuft bereits (Symbol oben in der Menüleiste).")
        return

    config = load_config()
    if config is None or setup_requested:
        from setup_wizard import run_setup_wizard

        saved: dict = {}
        run_setup_wizard(saved.update)
        if saved:
            config = saved
        elif config is None:
            log.info("Einrichtung abgebrochen - Programm endet")
            return
        # Settings window closed without saving: keep running as before.
    _start(config)


# -------------------------------------------------------------- Windows --

def _kernel32():
    import ctypes

    return ctypes.WinDLL("kernel32", use_last_error=True)


def _is_running() -> bool:
    """Whether a print program already runs, without taking the lock."""
    import ctypes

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
    import ctypes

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


def _main_windows() -> None:
    import keepalive
    from keepalive import KEEPALIVE_ARG
    from updater import UPDATED_FROM_ARG, delete_old_file_later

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
            _show_message("NettoDesk Agent", "Der Agent läuft bereits (Symbol unten rechts neben der Uhr).")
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


def _smoke_test() -> int:
    """CI check of the built program: imports, version and printer list, no GUI."""
    from printing import list_printers

    print(f"NettoDesk Agent {VERSION} ({sys.platform})")
    print(f"Drucker: {list_printers()}")
    return 0


def main() -> None:
    if SMOKE_TEST_ARG in sys.argv:
        sys.exit(_smoke_test())
    setup_logging(VERSION)
    if IS_MACOS:
        _main_macos()
    elif IS_WINDOWS:
        _main_windows()
    else:  # Linux dev run: same flow as macOS, CUPS printing included
        _main_macos()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.critical("Fehler beim Start", exc_info=True)
        if "--keepalive" in sys.argv:
            sys.exit(1)  # no window from the background task; the log has it
        _show_message("NettoDesk Agent - Fehler", traceback.format_exc(), error=True)
        sys.exit(1)
