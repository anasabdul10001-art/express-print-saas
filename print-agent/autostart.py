"""
Registers the agent to launch automatically when the user logs in.

Windows: the per-user registry Run key (HKCU) rather than the Startup
folder or a Scheduled Task - HKCU needs no admin rights and is the
standard place a small per-user tool adds itself.

macOS: a per-user LaunchAgent plist in ~/Library/LaunchAgents with
RunAtLoad. Deliberately no KeepAlive: "Beenden" in the menu must really
end the program (it also removes the plist), and the next manual start
registers it again if the setting is on. The plist alone is enough for
the next login - we never bootstrap it into the running session, which
would only start a second copy that the single-instance lock rejects.
"""

import os
import plistlib
import subprocess
import sys

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "ExpressPrintAgent"

LAUNCH_AGENT_LABEL = "com.nettodesk.agent"


def launch_agent_path(home: str | None = None) -> str:
    return os.path.join(home or os.path.expanduser("~"), "Library", "LaunchAgents", f"{LAUNCH_AGENT_LABEL}.plist")


def launch_agent_plist(executable: str) -> bytes:
    """The LaunchAgent definition. RunAtLoad only - no KeepAlive (see above)."""
    return plistlib.dumps(
        {
            "Label": LAUNCH_AGENT_LABEL,
            "ProgramArguments": [executable],
            "RunAtLoad": True,
            # A GUI session program: it shows a menu-bar icon and windows.
            "LimitLoadToSessionType": "Aqua",
        }
    )


def _enable_macos() -> None:
    path = launch_agent_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(launch_agent_plist(sys.executable))


def _disable_macos() -> None:
    path = launch_agent_path()
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    # If launchd already loaded it this session, unload it too so a later
    # login in the same session does not resurrect a quit program.
    try:
        subprocess.run(
            ["launchctl", "bootout", f"gui/{os.getuid()}/{LAUNCH_AGENT_LABEL}"],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def enable_autostart() -> None:
    # sys.executable is the running program itself when frozen by
    # PyInstaller (the .exe on Windows, the binary inside the .app on
    # macOS); in dev it points at the Python interpreter, which is fine
    # for testing but not meant for the built program's actual install.
    if sys.platform == "darwin":
        _enable_macos()
        return
    if sys.platform != "win32":
        return
    import winreg

    target = f'"{sys.executable}"'
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, target)


def disable_autostart() -> None:
    if sys.platform == "darwin":
        _disable_macos()
        return
    if sys.platform != "win32":
        return
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, VALUE_NAME)
    except FileNotFoundError:
        pass


def is_autostart_enabled() -> bool:
    if sys.platform == "darwin":
        return os.path.exists(launch_agent_path())
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, VALUE_NAME)
            return True
    except FileNotFoundError:
        return False
