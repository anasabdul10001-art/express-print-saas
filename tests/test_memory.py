import sys

import pytest

from app.core import memory


def _rss_mb():
    with open("/proc/self/status") as f:
        return int(next(line for line in f if line.startswith("VmRSS")).split()[1]) / 1024


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="glibc only")
def test_large_blocks_go_back_to_the_system():
    assert memory.return_large_blocks()
    before = _rss_mb()
    for _ in range(3):
        blocks = [b"x" * (5 * 1024 * 1024) for _ in range(10)]
        small = object()  # allocated after the blocks
        assert _rss_mb() - before > 40
        del blocks
        assert _rss_mb() - before < 10
    del small


def test_other_systems_are_left_alone(monkeypatch):
    monkeypatch.setattr(memory.sys, "platform", "win32")
    assert memory.return_large_blocks() is False
