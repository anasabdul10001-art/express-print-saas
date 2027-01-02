"""
Keeps the installed program up to date on its own.

A minute after start and then every few hours it asks GitHub for the newest
release (tag "print-agent-vX.Y.Z"). If that is newer than VERSION it downloads
PrintAgentSetup.exe next to the running .exe, checks it against the SHA-256
GitHub publishes for the file, waits until nothing is printing, swaps the
files and starts the new program, which takes over with the same settings
(config.json lives in %APPDATA%, not next to the .exe).

Windows lets a running .exe be renamed but not overwritten, hence the swap:
running.exe -> running.exe.old, download -> running.exe. The new program
deletes the .old file once it has run for a while.

Only active in the built .exe - running main.py from source never updates.
"""

import hashlib
import os
import subprocess
import sys
import threading
import time

import requests

from logbook import log
from printing import PRINT_LOCK
from version import VERSION

# Not releases/latest: the repository also publishes other releases (the
# Flutter app), and "latest" once pointed at one of those, so no update
# was ever found. List releases and pick the newest print-agent-v* tag.
RELEASES_API = "https://api.github.com/repos/anasabdul10001-art/express-print-saas/releases?per_page=30"
ASSET_NAME = "PrintAgentSetup.exe"
TAG_PREFIX = "print-agent-v"

FIRST_CHECK_SECONDS = 60
CHECK_EVERY_SECONDS = 6 * 3600
DELETE_OLD_AFTER_SECONDS = 120

UPDATED_FROM_ARG = "--updated-from"
OLD_SUFFIX = ".old"
NEW_SUFFIX = ".new"


def parse_version(value: str | None) -> tuple[int, ...] | None:
    try:
        return tuple(int(part) for part in (value or "").strip().split("."))
    except ValueError:
        return None


def find_update(release, current: str = VERSION) -> dict | None:
    """The download for a newer release, or None. Accepts the releases list
    (newest print-agent-v* wins, other releases are ignored) or one release.
    A release without the published SHA-256 of the file is never installed."""
    if isinstance(release, list):
        candidates = [r for r in release
                      if (r or {}).get("tag_name", "").startswith(TAG_PREFIX)]
        if not candidates:
            return None
        release = max(candidates,
                      key=lambda r: parse_version(r["tag_name"][len(TAG_PREFIX):]) or ())
    tag = release.get("tag_name") or ""
    if not tag.startswith(TAG_PREFIX):
        return None
    version = tag[len(TAG_PREFIX):]
    new, old = parse_version(version), parse_version(current)
    if not new or not old or new <= old:
        return None
    for asset in release.get("assets") or []:
        digest = asset.get("digest") or ""
        if asset.get("name") == ASSET_NAME and digest.startswith("sha256:"):
            return {"version": version, "url": asset["browser_download_url"], "sha256": digest[len("sha256:"):].lower()}
    return None


def download_verified(url: str, sha256: str, target: str) -> None:
    """Writes the file to `target` only if its SHA-256 matches; raises otherwise."""
    digest = hashlib.sha256()
    partial = target + ".part"
    try:
        with requests.get(url, stream=True, timeout=60) as response:
            response.raise_for_status()
            with open(partial, "wb") as f:
                for chunk in response.iter_content(chunk_size=1 << 16):
                    digest.update(chunk)
                    f.write(chunk)
        if digest.hexdigest() != sha256:
            raise ValueError("Prüfsumme des Downloads stimmt nicht")
        os.replace(partial, target)
    finally:
        if os.path.exists(partial):
            os.remove(partial)


def swap_files(exe: str, new_file: str) -> None:
    """running.exe -> .old, new file -> running.exe; puts the old one back on failure."""
    old = exe + OLD_SUFFIX
    if os.path.exists(old):
        os.remove(old)
    os.replace(exe, old)
    try:
        os.replace(new_file, exe)
    except OSError:
        os.replace(old, exe)
        raise


def start_new_program(exe: str) -> None:
    env = dict(os.environ)
    # Without this the new .exe would reuse this one's unpacked files.
    for key in list(env):
        if key.startswith("_PYI") or key == "_MEIPASS2":
            del env[key]
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([exe, UPDATED_FROM_ARG, VERSION], env=env, close_fds=True, creationflags=flags)


def delete_old_file_later() -> None:
    """Removes the previous version's .old file once this one has run a while."""
    if not getattr(sys, "frozen", False):
        return

    def run():
        time.sleep(DELETE_OLD_AFTER_SECONDS)
        old = sys.executable + OLD_SUFFIX
        for _ in range(10):
            try:
                if os.path.exists(old):
                    os.remove(old)
                return
            except OSError:  # the old program may still be closing
                time.sleep(30)

    threading.Thread(target=run, daemon=True).start()


class Updater:
    def __init__(self, on_status, on_exit):
        self.on_status = on_status
        self.on_exit = on_exit  # ends this program; called after the new one was started
        self._stop_event = threading.Event()

    def start(self) -> None:
        if not getattr(sys, "frozen", False):
            return
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self) -> None:
        self._stop_event.set()

    def _run(self) -> None:
        if self._stop_event.wait(FIRST_CHECK_SECONDS):
            return
        while not self._stop_event.is_set():
            try:
                self.check_and_install()
            except Exception as exc:  # noqa: BLE001 - a failed update must never stop printing
                log.warning("Update nicht möglich: %s", exc)
                self.on_status(f"Update nicht möglich: {exc}")
            if self._stop_event.wait(CHECK_EVERY_SECONDS):
                return

    def check_and_install(self) -> None:
        response = requests.get(RELEASES_API, timeout=15, headers={"Accept": "application/vnd.github+json"})
        response.raise_for_status()
        update = find_update(response.json())
        if not update:
            return

        log.info("Update auf Version %s gefunden", update["version"])
        exe = sys.executable
        new_file = exe + NEW_SUFFIX
        self.on_status(f"Lade Version {update['version']} herunter...")
        download_verified(update["url"], update["sha256"], new_file)

        # Held until this program ends: nothing may start printing during the swap.
        PRINT_LOCK.acquire()
        try:
            swap_files(exe, new_file)
            start_new_program(exe)
        except Exception:
            PRINT_LOCK.release()
            if os.path.exists(new_file):
                os.remove(new_file)
            raise
        self.on_exit()
