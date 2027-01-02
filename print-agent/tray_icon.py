"""
The little icon in the Windows system tray / macOS menu bar. This is the
whole "UI" once the agent is set up - a color to glance at (green = fine,
red = needs attention) and a menu for the things a seller might need
mid-run: status, a test print, the log, change settings, or quit.

Platform differences kept in here:
- Windows updates itself (updater.py); macOS does not yet - its menu
  entry opens the download page instead of swapping an unsigned .app.
- On macOS the settings window cannot open from the menu-bar thread
  (Tk needs the main thread), so "Einstellungen ändern" restarts the
  program with --setup and the wizard runs before the menu bar returns.
- "Beenden" also switches the login start off, on both systems, so the
  program stays off until the seller starts it again by hand.
"""

import os
import subprocess
import sys
import threading
import time
import webbrowser

import pystray
from PIL import Image, ImageDraw

from agent_core import PrintAgentWorker
from autostart import disable_autostart
from folder_watcher import FolderWatcher, split_list
from logbook import LOG_PATH, log
from version import VERSION

IS_MACOS = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"
RELEASES_URL = "https://github.com/anasabdul10001-art/express-print-saas/releases?q=print-agent-v&expanded=true"


def _make_icon_image(color: str) -> Image.Image:
    size = 64
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((4, 4, size - 4, size - 4), fill=color)
    return image


ICON_OK = _make_icon_image("#22c55e")
ICON_WARN = _make_icon_image("#ef4444")


def run_tray_app(config: dict) -> None:
    state = {"status_text": "Startet...", "config": config}

    def on_status(text: str) -> None:
        if text != state["status_text"]:
            log.info("Status: %s", text)
        state["status_text"] = text
        is_ok = text.startswith("Verbunden") or text.startswith("Drucke")
        icon.icon = ICON_OK if is_ok else ICON_WARN
        icon.title = f"NettoDesk Agent - {text}"
        # pystray rebuilds the menu lazily from these callables, so no
        # explicit "refresh" call is needed for the status line below.

    worker = PrintAgentWorker(config, on_status)
    watchers: list[FolderWatcher] = []

    def notify(message: str) -> None:
        # Printing happens with no clicks, so say what happened.
        log.info("Meldung: %s", message)
        try:
            icon.notify(message[:250], "NettoDesk Agent")
        except Exception:  # noqa: BLE001 - a missing notification must not affect printing
            pass

    def stop_folder_watchers() -> None:
        for watcher in watchers:
            watcher.stop()
        watchers.clear()

    def start_folder_watcher(cfg: dict) -> None:
        stop_folder_watchers()
        paper_mm = (cfg.get("paper_width_mm", 100), cfg.get("paper_height_mm", 150))
        for folder in split_list(cfg.get("watch_folder")):
            watcher = FolderWatcher(
                folder, cfg["printer_name"], cfg.get("watch_rotation", 0), on_status, paper_mm,
                patterns=cfg.get("watch_patterns") or "", on_result=notify,
            )
            watcher.start()
            watchers.append(watcher)

    def status_menu_text(_item):
        return state["status_text"]

    def test_print(_icon, _item):
        cfg = state["config"]
        paper_mm = (cfg.get("paper_width_mm", 100), cfg.get("paper_height_mm", 150))

        def run():
            from test_label import print_test_label

            try:
                print_test_label(cfg["printer_name"], paper_mm)
                notify(f"Testdruck an {cfg['printer_name']} gesendet.")
            except Exception as exc:  # noqa: BLE001 - shown to the seller, not raised
                notify(f"Testdruck fehlgeschlagen: {exc}")

        threading.Thread(target=run, daemon=True).start()

    def open_log(_icon, _item):
        try:
            if IS_MACOS:
                subprocess.Popen(["open", LOG_PATH])
            elif IS_WINDOWS:
                os.startfile(LOG_PATH)  # noqa: S606 - the seller's own log file
            else:
                subprocess.Popen(["xdg-open", LOG_PATH])
        except OSError as exc:
            notify(f"Protokoll konnte nicht geöffnet werden: {exc}")

    def check_updates(_icon, _item):
        webbrowser.open(RELEASES_URL)

    settings_open = threading.Lock()

    def open_settings(_icon, _item):
        if IS_MACOS:
            # Tk must own the main thread on macOS, and the menu bar owns
            # it here - hand over to a fresh copy that shows the wizard
            # first and then comes back as the menu-bar program. The
            # single-instance lock makes it wait until this copy is gone.
            log.info("Einstellungen geöffnet (Neustart mit --setup)")
            command = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, sys.argv[0]]
            subprocess.Popen([*command, "--setup"], close_fds=True)
            stop_everything()
            icon.stop()
            return
        if not settings_open.acquire(blocking=False):
            return  # the window is already there
        log.info("Einstellungen geöffnet")
        # Printing goes on with the old settings until new ones are saved. If the window is
        # closed without saving, nothing changes.
        # Import here, not at module load, so the setup wizard's tkinter
        # window only ever appears when explicitly requested.
        from setup_wizard import run_setup_wizard

        def restart_with(new_config: dict):
            nonlocal worker
            log.info("Neue Einstellungen gespeichert")
            state["config"] = new_config
            worker.stop()
            worker = PrintAgentWorker(new_config, on_status)
            worker.start()
            start_folder_watcher(new_config)

        def show_window():
            try:
                run_setup_wizard(restart_with)
            finally:
                log.info("Einstellungen geschlossen")
                settings_open.release()

        threading.Thread(target=show_window, daemon=True).start()

    def stop_everything() -> None:
        if updater is not None:
            updater.stop()
        worker.stop()
        stop_folder_watchers()

    def quit_app(icon, _item):
        log.info("Beenden im Menü gewählt")
        if IS_WINDOWS:
            import keepalive

            if keepalive.is_frozen():
                keepalive.disable_task()  # otherwise Windows would start it again within minutes
        # Stays off until started by hand again; that start re-registers
        # the login start if the setting is on.
        disable_autostart()
        stop_everything()
        icon.stop()

    def exit_for_update():
        # The new version is already starting and waits for this one to end.
        log.info("Beendet für das Update - die neue Version startet")
        stop_everything()
        try:
            icon.stop()
        finally:
            time.sleep(0.5)
            os._exit(0)

    updater = None
    if IS_WINDOWS:
        from updater import Updater

        updater = Updater(on_status, exit_for_update)

    def on_visible(tray):
        tray.visible = True
        if IS_WINDOWS:
            from updater import UPDATED_FROM_ARG

            if UPDATED_FROM_ARG in sys.argv:
                time.sleep(2)
                notify(f"NettoDesk Agent wurde auf Version {VERSION} aktualisiert.")

    menu_items = [
        pystray.MenuItem(status_menu_text, None, enabled=False),
        pystray.MenuItem(f"Version {VERSION}", None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Testdruck", test_print),
        pystray.MenuItem("Einstellungen ändern", open_settings),
        pystray.MenuItem("Protokoll öffnen", open_log),
    ]
    if not IS_WINDOWS:
        menu_items.append(pystray.MenuItem("Nach Updates suchen", check_updates))
    menu_items += [pystray.Menu.SEPARATOR, pystray.MenuItem("Beenden", quit_app)]

    icon = pystray.Icon(
        "ExpressPrintAgent",
        ICON_OK,
        "NettoDesk Agent",
        menu=pystray.Menu(*menu_items),
    )

    worker.start()
    start_folder_watcher(config)
    if updater is not None:
        updater.start()
    icon.run(setup=on_visible)
