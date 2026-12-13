"""
Entry point for the NettoDesk Agent.

First run (no config yet): shows the setup wizard, then starts the tray app.
Every run after that: goes straight to the tray app with the saved config.

Built as a --windowed PyInstaller exe (see build.ps1), so there is no
console to print errors to - an unexpected crash here would otherwise just
silently vanish, which is confusing for a non-technical user. Any
unhandled exception is shown in a message box instead.
"""

import ctypes
import sys
import time
import traceback

from autostart import enable_autostart
from config import load_config
from updater import UPDATED_FROM_ARG, delete_old_file_later


def _start(config: dict) -> None:
    enable_autostart()
    from tray_icon import run_tray_app

    run_tray_app(config)


def _already_running(wait_seconds: float = 0) -> bool:
    # Two copies watching the same folder would print every label twice.
    # After an update the old program is still closing, so the new one waits.
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    deadline = time.monotonic() + wait_seconds
    while True:
        # The handle is deliberately never closed: it lives as long as the process.
        handle = kernel32.CreateMutexW(None, False, "NettoDeskAgent")
        if ctypes.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
            return False
        kernel32.CloseHandle(handle)
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.5)


def main() -> None:
    after_update = UPDATED_FROM_ARG in sys.argv
    if _already_running(wait_seconds=60 if after_update else 0):
        if after_update:
            return
        import tkinter.messagebox as messagebox

        messagebox.showinfo("NettoDesk Agent", "Der Agent läuft bereits (Symbol unten rechts neben der Uhr).")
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
        import tkinter.messagebox as messagebox

        messagebox.showerror("NettoDesk Agent - Fehler", traceback.format_exc())
        sys.exit(1)
