"""The print agent's download-folder printing: only new labels, only matching names, nothing moved."""

import importlib
import io
import sys
import types
from pathlib import Path

import pytest
from pypdf import PdfWriter

_AGENT_DIR = Path(__file__).parent.parent / "print-agent"


@pytest.fixture
def watcher_module(monkeypatch):
    """folder_watcher with the Windows-only printing module and the PDF fitting faked."""
    printed = []

    def print_pdf(path, printer, rotation, fit_to_page=False, paper_mm=None):
        printed.append(printer)

    monkeypatch.setitem(sys.modules, "printing", types.SimpleNamespace(print_pdf=print_pdf))
    monkeypatch.setitem(
        sys.modules, "label_fit",
        types.SimpleNamespace(DEFAULT_PAPER_MM=(100, 150), fit_label_to_paper=lambda *args: None),
    )
    monkeypatch.syspath_prepend(str(_AGENT_DIR))
    monkeypatch.delitem(sys.modules, "folder_watcher", raising=False)
    module = importlib.import_module("folder_watcher")
    module.printed = printed
    yield module
    sys.modules.pop("folder_watcher", None)


def _pdf(creator="eBay Bulk Labels"):
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    if creator:
        writer.add_metadata({"/Creator": creator})
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _download(folder, name, content=None):
    (folder / name).write_bytes(_pdf() if content is None else content)


def _scan(watcher, times=4):
    for _ in range(times):
        watcher._scan_once()


def _watcher(module, folder, results=None, patterns="eBay label*.pdf"):
    watcher = module.FolderWatcher(
        str(folder), "Labels", 0, lambda text: None, patterns=patterns,
        on_result=None if results is None else results.append,
    )
    watcher._scan_once()  # what start() does before its thread runs
    return watcher


def test_prints_a_new_matching_download_once_and_leaves_it_there(tmp_path, watcher_module):
    watcher = _watcher(watcher_module, tmp_path)
    _download(tmp_path, "eBay label 1.pdf")

    _scan(watcher, 10)

    assert watcher_module.printed == ["Labels"]
    assert [p.name for p in tmp_path.iterdir()] == ["eBay label 1.pdf"]


def test_never_prints_old_files_or_other_documents(tmp_path, watcher_module):
    _download(tmp_path, "eBay label old.pdf")
    watcher = _watcher(watcher_module, tmp_path)
    _download(tmp_path, "Rechnung_10.pdf")

    _scan(watcher)

    assert watcher_module.printed == []


def test_name_match_ignores_case_and_accepts_several_patterns(tmp_path, watcher_module):
    watcher = _watcher(watcher_module, tmp_path, patterns="eBay label*.pdf; internetmarke*.pdf")
    _download(tmp_path, "EBAY LABEL 2 (1).PDF")
    _download(tmp_path, "Internetmarke.pdf")

    _scan(watcher)

    assert len(watcher_module.printed) == 2


def test_waits_while_the_file_is_still_empty(tmp_path, watcher_module):
    watcher = _watcher(watcher_module, tmp_path)
    _download(tmp_path, "eBay label 3.pdf", b"")
    _scan(watcher)
    assert watcher_module.printed == []

    _download(tmp_path, "eBay label 3.pdf")
    _scan(watcher)
    assert len(watcher_module.printed) == 1


def test_downloading_again_after_deleting_prints_again(tmp_path, watcher_module):
    _download(tmp_path, "eBay label 4.pdf")
    watcher = _watcher(watcher_module, tmp_path)

    (tmp_path / "eBay label 4.pdf").unlink()
    _scan(watcher, 1)
    _download(tmp_path, "eBay label 4.pdf")
    _scan(watcher)

    assert len(watcher_module.printed) == 1


def test_a_failed_print_is_reported_and_not_retried(tmp_path, watcher_module, monkeypatch):
    attempts = []

    def fail(*args, **kwargs):
        attempts.append(1)
        raise RuntimeError("Drucker weg")

    monkeypatch.setattr(watcher_module, "print_pdf", fail)
    results = []
    watcher = _watcher(watcher_module, tmp_path, results)
    _download(tmp_path, "eBay label 5.pdf")

    _scan(watcher, 10)

    assert len(attempts) == 1
    assert "NICHT gedruckt" in results[0]
    assert (tmp_path / "eBay label 5.pdf").exists()


def test_labels_only_folder_still_prints_everything_and_moves_it(tmp_path, watcher_module):
    (tmp_path / "Gedruckt").mkdir()
    watcher = watcher_module.FolderWatcher(str(tmp_path), "Labels", 0, lambda text: None)
    _download(tmp_path, "anything.pdf")

    _scan(watcher)

    assert len(watcher_module.printed) == 1
    assert (tmp_path / "Gedruckt" / "anything.pdf").exists()


def test_prints_a_deutsche_post_label(tmp_path, watcher_module):
    watcher = _watcher(watcher_module, tmp_path)
    _download(tmp_path, "eBay label 6.pdf", _pdf("Deutsche Post AG"))

    _scan(watcher)

    assert len(watcher_module.printed) == 1


@pytest.mark.parametrize("content", [_pdf("Microsoft Word"), _pdf(None), b"%PDF-1.4 broken"])
def test_a_matching_name_without_a_label_signature_is_not_printed(tmp_path, watcher_module, content):
    results = []
    watcher = _watcher(watcher_module, tmp_path, results)
    _download(tmp_path, "eBay label 7.pdf", content)

    _scan(watcher, 10)

    assert watcher_module.printed == []
    assert len(results) == 1 and "NICHT gedruckt" in results[0]
    assert (tmp_path / "eBay label 7.pdf").exists()
