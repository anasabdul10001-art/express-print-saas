"""Opening the print program's settings must neither stop printing nor swallow a print job."""

import importlib
import sys
import threading
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_AGENT_DIR = Path(__file__).parent.parent / "print-agent"
_MODULES = ("config", "logbook", "keepalive", "version", "agent_core", "folder_watcher", "printing", "updater",
            "setup_wizard", "tray_icon")


@pytest.fixture
def load(monkeypatch, tmp_path):
    """The program's modules, without Windows, a screen or a printer."""
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.syspath_prepend(str(_AGENT_DIR))
    for name in _MODULES:
        monkeypatch.delitem(sys.modules, name, raising=False)
    for name in ("pystray", "printing", "folder_watcher", "updater", "tkinter", "PIL", "PIL.Image", "PIL.ImageDraw"):
        monkeypatch.setitem(sys.modules, name, MagicMock())
    yield importlib.import_module
    for name in _MODULES:
        sys.modules.pop(name, None)


def test_the_connection_check_does_not_ask_for_a_print_job(load, monkeypatch):
    wizard = load("setup_wizard")
    asked = []
    answer = types.SimpleNamespace(status_code=200)
    monkeypatch.setattr(wizard.requests, "get", lambda url, **kw: asked.append(url) or answer)
    assert wizard._test_credentials("agent-1", "key") is None
    assert [url.rsplit("/", 1)[1] for url in asked] == ["check"]
    answer.status_code = 401
    assert "API-Key" in wizard._test_credentials("agent-1", "key")


@pytest.fixture
def tray(load, monkeypatch):
    """Starts the tray program with fake workers; returns (workers, open settings, the window)."""
    module = load("tray_icon")
    workers, items = [], {}

    class Worker:
        def __init__(self, config, on_status):
            self.config, self.running = config, False
            workers.append(self)

        def start(self):
            self.running = True

        def stop(self):
            self.running = False

    window = types.SimpleNamespace(opened=0, close=threading.Event(), save=None)

    def run_setup_wizard(on_saved):
        window.opened += 1
        window.shown.set()
        window.close.wait(5)
        if window.save:
            on_saved(window.save)

    window.shown = threading.Event()
    monkeypatch.setattr(module, "PrintAgentWorker", Worker)
    monkeypatch.setitem(sys.modules, "setup_wizard", types.SimpleNamespace(run_setup_wizard=run_setup_wizard))
    monkeypatch.setattr(module.pystray, "MenuItem", lambda text, action, **kw: items.__setitem__(text, action))
    module.run_tray_app({"printer_name": "A"})

    def open_settings():
        before = set(threading.enumerate())
        items["Einstellungen ändern"](None, None)
        return next(iter(set(threading.enumerate()) - before), None)

    return workers, open_settings, window


def test_printing_goes_on_while_the_settings_are_open_or_closed_unsaved(tray):
    workers, open_settings, window = tray
    thread = open_settings()
    assert window.shown.wait(5) and workers[0].running
    window.close.set()
    thread.join(5)
    assert len(workers) == 1 and workers[0].running


def test_saving_switches_to_the_new_settings(tray):
    workers, open_settings, window = tray
    window.save = {"printer_name": "B"}
    thread = open_settings()
    window.close.set()
    thread.join(5)
    assert [w.running for w in workers] == [False, True] and workers[1].config == {"printer_name": "B"}


def test_the_settings_open_only_once_at_a_time(tray):
    _, open_settings, window = tray
    thread = open_settings()
    assert window.shown.wait(5)
    assert open_settings() is None and window.opened == 1
    window.close.set()
    thread.join(5)
    again = open_settings()  # closed: can be opened again
    again and again.join(5)
    assert window.opened == 2
