"""The print program's self-update: only newer, only verified, never mid-print."""

import hashlib
import importlib
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

_AGENT_DIR = Path(__file__).parent.parent / "print-agent"
NEW_EXE = b"new program bytes"


@pytest.fixture
def updater(monkeypatch):
    """updater with the Windows-only printing module faked."""
    monkeypatch.setitem(sys.modules, "printing", types.SimpleNamespace(PRINT_LOCK=threading.Lock()))
    monkeypatch.syspath_prepend(str(_AGENT_DIR))
    for name in ("updater", "version"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    return importlib.import_module("updater")


def _release(tag="print-agent-v9.0.0", digest=None, name="PrintAgentSetup.exe"):
    digest = digest if digest is not None else "sha256:" + hashlib.sha256(NEW_EXE).hexdigest()
    return {"tag_name": tag, "assets": [{"name": name, "digest": digest, "browser_download_url": "https://example.test/x.exe"}]}


class _Response:
    def __init__(self, body=b"", json_data=None):
        self.body, self.json_data = body, json_data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        yield self.body

    def json(self):
        return self.json_data


def test_find_update_only_for_a_newer_verified_release(updater):
    assert updater.find_update(_release(), current="1.2.0")["version"] == "9.0.0"
    assert updater.find_update(_release(tag="print-agent-v1.2.0"), current="1.2.0") is None
    assert updater.find_update(_release(tag="print-agent-v1.10.0"), current="1.9.0") is not None
    assert updater.find_update(_release(tag="print-agent-v1.1.0"), current="1.2.0") is None
    assert updater.find_update(_release(tag="v9.0.0"), current="1.2.0") is None
    assert updater.find_update(_release(digest=""), current="1.2.0") is None
    assert updater.find_update(_release(name="Other.exe"), current="1.2.0") is None


def test_download_is_kept_only_when_the_checksum_matches(updater, monkeypatch, tmp_path):
    target = tmp_path / "agent.exe.new"
    monkeypatch.setattr(updater.requests, "get", lambda *a, **k: _Response(NEW_EXE))
    updater.download_verified("u", hashlib.sha256(NEW_EXE).hexdigest(), str(target))
    assert target.read_bytes() == NEW_EXE

    target.unlink()
    with pytest.raises(ValueError):
        updater.download_verified("u", "0" * 64, str(target))
    assert list(tmp_path.iterdir()) == []


def test_swap_keeps_the_old_file_and_restores_it_on_failure(updater, tmp_path):
    exe, new = tmp_path / "agent.exe", tmp_path / "agent.exe.new"
    exe.write_bytes(b"old")
    new.write_bytes(b"new")
    updater.swap_files(str(exe), str(new))
    assert exe.read_bytes() == b"new"
    assert (tmp_path / "agent.exe.old").read_bytes() == b"old"

    exe.write_bytes(b"current")
    with pytest.raises(OSError):
        updater.swap_files(str(exe), str(tmp_path / "missing.new"))
    assert exe.read_bytes() == b"current"


def test_new_program_starts_with_a_clean_environment(updater, monkeypatch):
    started = {}
    monkeypatch.setattr(subprocess, "DETACHED_PROCESS", 8, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, raising=False)
    monkeypatch.setattr(updater.subprocess, "Popen", lambda args, **kw: started.update(args=args, env=kw["env"]))
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", "C:/old")
    monkeypatch.setenv("_MEIPASS2", "C:/old")
    updater.start_new_program("C:/agent.exe")
    assert started["args"] == ["C:/agent.exe", "--updated-from", updater.VERSION]
    assert "_PYI_APPLICATION_HOME_DIR" not in started["env"] and "_MEIPASS2" not in started["env"]
    assert started["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


def test_check_and_install_swaps_restarts_and_holds_the_print_lock(updater, monkeypatch, tmp_path):
    exe = tmp_path / "agent.exe"
    exe.write_bytes(b"old")
    monkeypatch.setattr(updater.sys, "executable", str(exe))
    responses = iter([_Response(json_data=_release()), _Response(NEW_EXE)])
    monkeypatch.setattr(updater.requests, "get", lambda *a, **k: next(responses))
    started, exited = [], []
    monkeypatch.setattr(updater, "start_new_program", started.append)

    updater.Updater(on_status=lambda text: None, on_exit=lambda: exited.append(True)).check_and_install()

    assert exe.read_bytes() == NEW_EXE
    assert started == [str(exe)] and exited == [True]
    assert updater.PRINT_LOCK.locked()  # nothing prints until the program has ended


def test_no_update_leaves_everything_alone(updater, monkeypatch, tmp_path):
    exe = tmp_path / "agent.exe"
    exe.write_bytes(b"old")
    monkeypatch.setattr(updater.sys, "executable", str(exe))
    monkeypatch.setattr(updater.requests, "get", lambda *a, **k: _Response(json_data=_release(tag="print-agent-v0.1.0")))
    exited = []
    updater.Updater(on_status=lambda text: None, on_exit=lambda: exited.append(True)).check_and_install()
    assert exe.read_bytes() == b"old" and exited == [] and not updater.PRINT_LOCK.locked()
