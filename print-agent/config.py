r"""
Local config for the Print Agent - one JSON file per user:
%APPDATA%\ExpressPrintAgent\config.json on Windows,
~/Library/Application Support/NettoDeskAgent/config.json on macOS.
Holds only what this one installation needs to talk to the backend and
print: which tenant/agent it is, its API key, and which locally-installed
printer to send labels to.

Deliberately NOT stored in the program's own install folder - the per-user
folder is writable without admin rights and survives a re-install/update.
The file holds the API key, so on macOS/Linux it is written owner-only
(0600) and atomically (temp file + rename), so a crash mid-save can never
leave a half-written config behind.
"""

import json
import os
import sys
import tempfile

API_BASE_URL = "https://express-print-saas.onrender.com"

APP_NAME = "ExpressPrintAgent"
MAC_APP_NAME = "NettoDeskAgent"


def _default_config_dir() -> str:
    # APPDATA always exists on Windows; tests also point it at a temp folder.
    appdata = os.environ.get("APPDATA")
    if appdata:
        return os.path.join(appdata, APP_NAME)
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", MAC_APP_NAME)
    if sys.platform == "win32":
        return os.path.join(os.path.expanduser("~"), "AppData", "Roaming", APP_NAME)
    return os.path.join(os.path.expanduser("~"), ".config", "nettodesk-agent")


CONFIG_DIR = _default_config_dir()
_CONFIG_DIR = CONFIG_DIR
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

REQUIRED_KEYS = ("agent_id", "api_key", "printer_name")


def load_config() -> dict | None:
    if not os.path.exists(CONFIG_PATH):
        return None
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None

    if not all(data.get(key) for key in REQUIRED_KEYS):
        return None
    return data


def save_config(
    agent_id: str,
    api_key: str,
    printer_name: str,
    watch_folder: str | None = None,
    watch_rotation: int = 0,
    paper_width_mm: int = 100,
    paper_height_mm: int = 150,
    watch_patterns: str = "",
    autostart: bool = True,
) -> None:
    # watch_folder/watch_rotation are optional - the hot-folder feature
    # (auto-print whatever new PDF lands in a chosen folder) is opt-in per
    # installation, since each customer's download habits differ.
    os.makedirs(_CONFIG_DIR, exist_ok=True)
    data = {
        "agent_id": agent_id,
        "api_key": api_key,
        "printer_name": printer_name,
        "watch_folder": watch_folder,
        "watch_rotation": watch_rotation,
        "paper_width_mm": paper_width_mm,
        "paper_height_mm": paper_height_mm,
        "watch_patterns": watch_patterns,
        "autostart": autostart,
    }
    fd, tmp_path = tempfile.mkstemp(dir=_CONFIG_DIR, prefix="config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, CONFIG_PATH)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
