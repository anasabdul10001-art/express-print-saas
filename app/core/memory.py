"""Gives freed memory back to the system (the server has 512 MB in total)."""

import ctypes
import sys

# glibc: blocks above this size get their own memory, which is returned the
# moment it is freed. Left alone, glibc raises the limit up to 32 MB after the
# first large answer and keeps the rest, so every big eBay read made the
# process larger for good.
M_MMAP_THRESHOLD = -3
LARGE_BLOCK = 256 * 1024


def return_large_blocks() -> bool:
    """True if the setting was accepted. Does nothing without glibc (Windows, macOS, Alpine)."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        return ctypes.CDLL("libc.so.6").mallopt(M_MMAP_THRESHOLD, LARGE_BLOCK) == 1
    except (OSError, AttributeError):
        return False
