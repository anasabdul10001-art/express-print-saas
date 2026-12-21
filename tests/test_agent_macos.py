"""The macOS print agent: CUPS printing for any printer, login start, status outbox.

Runs without a Mac, a printer or the backend: lp/lpstat are faked, so what
is checked is the parsing, the exact CUPS commands, and that a job is only
ever reported printed after CUPS confirms it - never on hope.
"""

import importlib
import io
import json
import plistlib
import subprocess
import sys
import types
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter

_AGENT_DIR = Path(__file__).parent.parent / "print-agent"
_MODULES = ("config", "logbook", "cups_printing", "printing", "autostart", "agent_core", "test_label", "version")


@pytest.fixture
def agent(monkeypatch, tmp_path):
    """The agent's modules with a temp config folder, as on a seller's Mac."""
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.syspath_prepend(str(_AGENT_DIR))
    for name in _MODULES:
        monkeypatch.delitem(sys.modules, name, raising=False)
    modules = types.SimpleNamespace(**{name: importlib.import_module(name) for name in _MODULES})
    yield modules
    for name in _MODULES:
        sys.modules.pop(name, None)


def _label_pdf(tmp_path, width_mm=100, height_mm=150):
    writer = PdfWriter()
    writer.add_blank_page(width=width_mm * 72 / 25.4, height=height_mm * 72 / 25.4)
    path = tmp_path / "label.pdf"
    with open(path, "wb") as f:
        writer.write(f)
    return str(path)


class FakeCups:
    """lp/lpstat with canned answers; records every command."""

    def __init__(self, printers=("Label_Printer", "Office_A4"), default="Label_Printer",
                 disabled=(), not_accepting=(), job_finishes=True, lp_error=None):
        self.printers = list(printers)
        self.default = default
        self.disabled = set(disabled)
        self.not_accepting = set(not_accepting)
        self.job_finishes = job_finishes
        self.lp_error = lp_error
        self.commands = []
        self.submitted = False

    def run(self, args, timeout=30):
        self.commands.append(args)
        out, code = "", 0
        if args[:2] == ["lpstat", "-p"] and len(args) == 2:
            out = "".join(
                f"printer {name} {'disabled' if name in self.disabled else 'is idle'}.  enabled since Mon\n"
                for name in self.printers
            )
        elif args[:2] == ["lpstat", "-d"]:
            out = f"system default destination: {self.default}\n" if self.default else "no system default destination\n"
        elif args[:2] == ["lpstat", "-p"]:
            name = args[2]
            out = f"printer {name} {'disabled since Mon' if name in self.disabled else 'is idle'}.  enabled since Mon\n"
        elif args[:2] == ["lpstat", "-a"]:
            name = args[2]
            out = f"{name} {'not accepting requests' if name in self.not_accepting else 'accepting requests'} since Mon\n"
        elif args[:3] == ["lpstat", "-W", "completed"]:
            out = "Label_Printer-7 seller 1024 Mon\n" if self.submitted and self.job_finishes else ""
        elif args[:3] == ["lpstat", "-W", "not-completed"]:
            out = "Label_Printer-7 seller 1024 Mon\n" if self.submitted and not self.job_finishes else ""
        elif args[0] == "lp":
            if self.lp_error:
                return subprocess.CompletedProcess(args, 1, "", self.lp_error)
            self.submitted = True
            out = "request id is Label_Printer-7 (1 file(s))\n"
        return subprocess.CompletedProcess(args, code, out, "")


@pytest.fixture
def cups(agent, monkeypatch):
    fake = FakeCups()
    monkeypatch.setattr(agent.cups_printing, "_run", fake.run)
    return fake


def test_discovers_every_installed_printer(agent, cups):
    assert agent.cups_printing.list_printers() == ["Label_Printer", "Office_A4"]
    assert agent.cups_printing.get_default_printer() == "Label_Printer"
    cups.default = None
    assert agent.cups_printing.get_default_printer() is None


def test_media_names_for_label_and_office_paper(agent):
    media = agent.cups_printing.media_name
    assert media((100, 150)) == "Custom.100x150mm"
    assert media((62, 100)) == "Custom.62x100mm"
    assert media((210, 297)) == "A4"


def test_prints_to_the_chosen_printer_at_the_configured_size(agent, cups, tmp_path):
    agent.cups_printing.print_pdf_cups(
        _label_pdf(tmp_path), "Label_Printer", paper_mm=(100, 150), poll_seconds=0,
    )
    lp = next(cmd for cmd in cups.commands if cmd[0] == "lp")
    assert lp[1:3] == ["-d", "Label_Printer"]
    assert "media=Custom.100x150mm" in lp
    assert "fit-to-page" not in lp


def test_fit_to_page_for_downloaded_labels(agent, cups, tmp_path):
    agent.cups_printing.print_pdf_cups(
        _label_pdf(tmp_path, 210, 297), "Label_Printer",
        fit_to_page=True, paper_mm=(100, 150), poll_seconds=0,
    )
    lp = next(cmd for cmd in cups.commands if cmd[0] == "lp")
    assert "fit-to-page" in lp
    assert "media=Custom.100x150mm" in lp


def test_unknown_or_paused_printer_fails_before_any_job(agent, cups, tmp_path):
    with pytest.raises(RuntimeError, match="nicht gefunden"):
        agent.cups_printing.print_pdf_cups(_label_pdf(tmp_path), "Gibts_Nicht", poll_seconds=0)
    cups.disabled.add("Label_Printer")
    with pytest.raises(RuntimeError, match="angehalten"):
        agent.cups_printing.print_pdf_cups(_label_pdf(tmp_path), "Label_Printer", poll_seconds=0)
    assert not any(cmd[0] == "lp" for cmd in cups.commands)


def test_lp_refusal_is_reported_with_its_reason(agent, cups, tmp_path):
    cups.lp_error = "lp: Error - The printer or class does not exist."
    with pytest.raises(RuntimeError, match="does not exist"):
        agent.cups_printing.print_pdf_cups(_label_pdf(tmp_path), "Label_Printer", poll_seconds=0)


def test_a_job_that_never_finishes_is_not_claimed_printed(agent, cups, tmp_path):
    cups.job_finishes = False
    with pytest.raises(RuntimeError, match="noch nicht fertig"):
        agent.cups_printing.print_pdf_cups(
            _label_pdf(tmp_path), "Label_Printer", wait_seconds=0, poll_seconds=0,
        )


def test_launch_agent_starts_at_login_without_keepalive(agent):
    plist = plistlib.loads(agent.autostart.launch_agent_plist("/Applications/NettoDesk Agent.app/Contents/MacOS/NettoDesk Agent"))
    assert plist["Label"] == "com.nettodesk.agent"
    assert plist["RunAtLoad"] is True
    assert "KeepAlive" not in plist
    assert plist["ProgramArguments"][0].endswith("NettoDesk Agent")


def test_config_roundtrip_keeps_autostart_choice(agent):
    agent.config.save_config("agent-1", "key", "Label_Printer", autostart=False)
    saved = agent.config.load_config()
    assert saved["printer_name"] == "Label_Printer"
    assert saved["autostart"] is False


def test_test_label_is_a_readable_pdf_at_paper_size(agent):
    data = agent.test_label.test_label_pdf("Label_Printer", (100, 150))
    page = PdfReader(io.BytesIO(data)).pages[0]
    assert round(float(page.mediabox.width) * 25.4 / 72) == 100
    assert round(float(page.mediabox.height) * 25.4 / 72) == 150


class FakeResponse:
    def __init__(self, status_code=200, payload=None, content=b""):
        self.status_code = status_code
        self._payload = payload or {}
        self.content = content

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise agent_core_requests_error(self.status_code)


def agent_core_requests_error(status):
    import requests

    return requests.HTTPError(f"{status}")


@pytest.fixture
def worker(agent, monkeypatch, tmp_path):
    """A worker whose printer and server are faked; records both."""
    printed, reports = [], []
    monkeypatch.setattr(agent.agent_core, "print_pdf", lambda *a, **kw: printed.append((a, kw)))
    monkeypatch.setattr(agent.agent_core, "REPORT_BACKOFF_SECONDS", (0, 0))
    monkeypatch.setattr(agent.agent_core, "OUTBOX_PATH", str(tmp_path / "outbox.json"))
    monkeypatch.setattr(agent.agent_core, "CONFIG_DIR", str(tmp_path))

    def patch(url, headers=None, json=None, timeout=None):
        reports.append(json)
        return FakeResponse(200)

    monkeypatch.setattr(agent.agent_core.requests, "patch", patch)
    w = agent.agent_core.PrintAgentWorker(
        {"agent_id": "a1", "api_key": "k", "printer_name": "Label_Printer",
         "paper_width_mm": 100, "paper_height_mm": 150},
        lambda text: None,
    )
    w.printed, w.reports = printed, reports
    return w


def _job_pdf(agent, monkeypatch, tmp_path):
    pdf = _label_pdf(tmp_path)
    content = Path(pdf).read_bytes()
    monkeypatch.setattr(
        agent.agent_core.requests, "get",
        lambda url, timeout=None: FakeResponse(200, content=content),
    )
    return {"id": "job-1", "label_pdf_url": "https://example.invalid/label.pdf", "rotation_degrees": 90}


def test_printed_is_reported_once_and_outbox_cleared(agent, worker, monkeypatch, tmp_path):
    worker._handle_job(_job_pdf(agent, monkeypatch, tmp_path))
    assert len(worker.printed) == 1
    assert worker.printed[0][1]["paper_mm"] == (100, 150)
    assert worker.reports == [{"status": "printed", "error_message": None}]
    assert not Path(agent.agent_core.OUTBOX_PATH).exists()


def test_lost_report_is_resent_without_reprinting(agent, worker, monkeypatch, tmp_path):
    attempts = {"n": 0}

    def flaky_patch(url, headers=None, json=None, timeout=None):
        attempts["n"] += 1
        if attempts["n"] <= 3:  # the whole first report round fails
            raise agent.agent_core.requests.ConnectionError("offline")
        worker.reports.append(json)
        return FakeResponse(200)

    monkeypatch.setattr(agent.agent_core.requests, "patch", flaky_patch)
    worker._handle_job(_job_pdf(agent, monkeypatch, tmp_path))
    assert len(worker.printed) == 1
    assert worker.reports == []  # printed, but the server does not know yet
    assert Path(agent.agent_core.OUTBOX_PATH).exists()

    assert worker._flush_outbox() is True  # next poll resends the report only
    assert len(worker.printed) == 1
    assert worker.reports == [{"status": "printed", "error_message": None}]


def test_crash_during_print_reports_uncertain_not_printed(agent, worker, tmp_path):
    Path(agent.agent_core.OUTBOX_PATH).write_text(
        json.dumps({"job_id": "job-9", "status": None, "error_message": None})
    )
    assert worker._flush_outbox() is True
    assert worker.reports[0]["status"] == "failed"
    assert "prüfen" in worker.reports[0]["error_message"]
