"""
Keeps the print program running, so an order never waits for a program that quietly stopped.

A Windows scheduled task of the user's own ("NettoDesk Agent", no admin rights needed) starts the
program with --keepalive every 2 minutes. While the program runs, Windows ignores those starts
(MultipleInstancesPolicy IgnoreNew), so nothing is started twice and nothing is unpacked again.
If the program has ended for any reason - a crash, an error, something closing it - the next run
starts it again, also right after the computer wakes up (StartWhenAvailable).

For that to work the running program must be the task's own run, so a normal start (Windows
autostart, a double-click, the new version after an update) hands over to the task and ends.
"Beenden" in the tray menu switches the task off until the program is started again.

Only active in the built .exe - running main.py from source changes nothing in Windows.
"""

import os
import subprocess
import sys
import tempfile
import time
from xml.sax.saxutils import escape

from logbook import log

TASK_NAME = "NettoDesk Agent"
KEEPALIVE_ARG = "--keepalive"
CHECK_EVERY = "PT2M"
_NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: schtasks must not flash a console


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def task_xml(exe: str, user: str) -> str:
    """The task definition. No time limit (the program runs for weeks), runs on battery too
    (laptops), never starts a second copy, catches up after sleep."""
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Startet den NettoDesk Agent neu, falls er nicht läuft, damit jedes Etikett gedruckt wird.</Description>
  </RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <Repetition>
        <Interval>{CHECK_EVERY}</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>2026-01-01T00:00:00</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(exe)}</Command>
      <Arguments>{KEEPALIVE_ARG}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def _schtasks(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["schtasks", *args], capture_output=True, text=True, timeout=30, creationflags=_NO_WINDOW)


def _current_user() -> str:
    domain, name = os.environ.get("USERDOMAIN", ""), os.environ.get("USERNAME", "")
    return f"{domain}\\{name}" if domain else name


def register_task(exe: str | None = None) -> bool:
    """Creates or replaces the task (switched on). False if Windows refused; the program then
    simply runs without the keep-alive, as before."""
    exe = exe or sys.executable
    fd, path = tempfile.mkstemp(suffix=".xml")
    try:
        with os.fdopen(fd, "w", encoding="utf-16") as f:
            f.write(task_xml(exe, _current_user()))
        result = _schtasks("/Create", "/TN", TASK_NAME, "/XML", path, "/F")
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Neustart-Aufgabe nicht angelegt: %s", exc)
        return False
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    if result.returncode != 0:
        log.warning("Neustart-Aufgabe nicht angelegt: %s", (result.stderr or result.stdout).strip())
        return False
    return True


def disable_task() -> None:
    """After "Beenden": no restarts until the program is started again."""
    try:
        result = _schtasks("/Change", "/TN", TASK_NAME, "/DISABLE")
        if result.returncode == 0:
            log.info("Neustart-Aufgabe ausgeschaltet (Beenden)")
        else:
            log.warning("Neustart-Aufgabe nicht ausgeschaltet: %s", (result.stderr or result.stdout).strip())
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Neustart-Aufgabe nicht ausgeschaltet: %s", exc)


def hand_over(is_running, wait_seconds: float = 45) -> bool:
    """Starts the task's run and waits until that program is up. True = this process may end.
    Retries for a while: right after an update the old program's run may still be finishing,
    and Windows ignores a start while it is."""
    if not register_task():
        return False
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        try:
            _schtasks("/Run", "/TN", TASK_NAME)
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("Neustart-Aufgabe nicht gestartet: %s", exc)
            return False
        for _ in range(10):
            time.sleep(1)
            if is_running():
                log.info("An die Neustart-Aufgabe übergeben")
                return True
    log.warning("Übergabe an die Neustart-Aufgabe hat nicht geklappt - läuft ohne")
    return False
