"""The print program's keep-alive task and log file: Windows restarts the program if it ever
ends, and what happened is written down."""

import importlib
import logging
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

_AGENT_DIR = Path(__file__).parent.parent / "print-agent"
NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


@pytest.fixture
def agent(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.syspath_prepend(str(_AGENT_DIR))
    for name in ("config", "logbook", "keepalive"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    keepalive = importlib.import_module("keepalive")
    logbook = importlib.import_module("logbook")
    yield keepalive, logbook, tmp_path
    for handler in list(logbook.log.handlers):
        handler.close()
        logbook.log.removeHandler(handler)


def _xml(keepalive, exe=r"C:\Programme\Netto & Desk\NettoDeskAgent.exe"):
    return ET.fromstring(keepalive.task_xml(exe, r"PC\Anas").replace('encoding="UTF-16"', ""))


def test_task_restarts_every_two_minutes_and_never_twice(agent):
    keepalive, _, _ = agent
    task = _xml(keepalive)
    assert task.find("t:Triggers/t:TimeTrigger/t:Repetition/t:Interval", NS).text == "PT2M"
    assert task.find("t:Triggers/t:TimeTrigger/t:Repetition/t:StopAtDurationEnd", NS).text == "false"
    settings = task.find("t:Settings", NS)
    assert settings.find("t:MultipleInstancesPolicy", NS).text == "IgnoreNew"
    assert settings.find("t:StartWhenAvailable", NS).text == "true"  # catches up after sleep


def test_task_never_stops_the_running_program(agent):
    keepalive, _, _ = agent
    settings = _xml(keepalive).find("t:Settings", NS)
    assert settings.find("t:ExecutionTimeLimit", NS).text == "PT0S"  # default would end it after 3 days
    assert settings.find("t:DisallowStartIfOnBatteries", NS).text == "false"  # laptops
    assert settings.find("t:StopIfGoingOnBatteries", NS).text == "false"
    assert settings.find("t:IdleSettings/t:StopOnIdleEnd", NS).text == "false"


def test_task_starts_this_exe_quietly_as_the_user(agent):
    keepalive, _, _ = agent
    task = _xml(keepalive)
    assert task.find("t:Actions/t:Exec/t:Command", NS).text == r"C:\Programme\Netto & Desk\NettoDeskAgent.exe"
    assert task.find("t:Actions/t:Exec/t:Arguments", NS).text == "--keepalive"
    principal = task.find("t:Principals/t:Principal", NS)
    assert principal.find("t:UserId", NS).text == r"PC\Anas"
    assert principal.find("t:LogonType", NS).text == "InteractiveToken"  # no password stored
    assert principal.find("t:RunLevel", NS).text == "LeastPrivilege"  # no admin


class _FakeSchtasks:
    def __init__(self, fail_create=False):
        self.calls = []
        self.fail_create = fail_create

    def __call__(self, *args):
        self.calls.append(args)
        code = 1 if (self.fail_create and args[0] == "/Create") else 0
        return subprocess.CompletedProcess(args, code, stdout="", stderr="Zugriff verweigert" if code else "")


def test_hand_over_starts_the_task_and_waits_until_it_runs(agent, monkeypatch):
    keepalive, _, _ = agent
    fake = _FakeSchtasks()
    monkeypatch.setattr(keepalive, "_schtasks", fake)
    monkeypatch.setattr(keepalive.time, "sleep", lambda _s: None)
    checks = iter([False, False, True])
    assert keepalive.hand_over(lambda: next(checks)) is True
    assert [c[0] for c in fake.calls] == ["/Create", "/Run"]
    assert fake.calls[0][:3] == ("/Create", "/TN", "NettoDesk Agent")


def test_hand_over_retries_the_start_while_the_old_run_ends(agent, monkeypatch):
    keepalive, _, _ = agent
    fake = _FakeSchtasks()
    monkeypatch.setattr(keepalive, "_schtasks", fake)
    monkeypatch.setattr(keepalive.time, "sleep", lambda _s: None)
    checks = iter([False] * 10 + [True])
    assert keepalive.hand_over(lambda: next(checks)) is True
    assert [c[0] for c in fake.calls] == ["/Create", "/Run", "/Run"]


def test_without_the_task_the_program_keeps_running_itself(agent, monkeypatch):
    keepalive, _, _ = agent
    fake = _FakeSchtasks(fail_create=True)
    monkeypatch.setattr(keepalive, "_schtasks", fake)
    assert keepalive.hand_over(lambda: True) is False  # caller then runs in-process, as before
    assert [c[0] for c in fake.calls] == ["/Create"]


def test_hand_over_gives_up_and_runs_itself(agent, monkeypatch):
    keepalive, _, _ = agent
    monkeypatch.setattr(keepalive, "_schtasks", _FakeSchtasks())
    monkeypatch.setattr(keepalive.time, "sleep", lambda _s: None)
    clock = iter(range(0, 10_000, 5))
    monkeypatch.setattr(keepalive.time, "monotonic", lambda: next(clock))
    assert keepalive.hand_over(lambda: False, wait_seconds=45) is False


def test_quit_switches_the_task_off(agent, monkeypatch):
    keepalive, _, _ = agent
    fake = _FakeSchtasks()
    monkeypatch.setattr(keepalive, "_schtasks", fake)
    keepalive.disable_task()
    assert fake.calls == [("/Change", "/TN", "NettoDesk Agent", "/DISABLE")]


def test_log_file_records_start_and_errors_on_threads(agent):
    _, logbook, tmp_path = agent
    logbook.setup_logging("9.9.9")
    import threading

    def boom():
        raise RuntimeError("kaputt")

    thread = threading.Thread(target=boom, name="Abfrage")
    thread.start()
    thread.join()
    for handler in logbook.log.handlers:
        handler.flush()
    text = (tmp_path / "ExpressPrintAgent" / "agent.log").read_text(encoding="utf-8")
    assert "Start: Version 9.9.9" in text
    assert "Unbehandelter Fehler im Thread Abfrage" in text and "kaputt" in text
    threading.excepthook = threading.__excepthook__
    sys.excepthook = sys.__excepthook__
