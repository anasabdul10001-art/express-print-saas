# NettoDesk Agent

The small program that runs on a seller's own computer, next to their
label printer - **Windows and macOS**, with **any printer** set up on
that computer (label printer, office printer, any make). It checks the
NettoDesk backend every few seconds for new print jobs and prints them
automatically - no manual clicking, no print dialog.

## How it works

1. First run: a small setup window asks for the **Agent-ID** and **API-Key**
   (both generated once in the dashboard under "Print-Agents" -> "+ Neuer
   Print-Agent"), which installed printer to use, and the paper/label
   size. A **Testdruck** button prints a test label right there.
2. After that, it lives as a small icon in the Windows system tray /
   macOS menu bar (green = fine, red = needs attention) and starts
   automatically at login (can be switched off in the settings;
   "Beenden" also switches the login start off until the next manual
   start). The menu shows the status and offers a test print, the
   settings, and the log file.
3. Every ~7 seconds it asks the backend for the next pending job
   (`GET /print-agents/{id}/next-job`), downloads the label PDF, prints
   it silently, and reports the result back
   (`PATCH /print-jobs/{id}/status`).

The status report is written to a small outbox file before printing and
only deleted once the server acknowledged it, so a lost connection,
sleep, or crash cannot silently lose it - and the label is never printed
twice just because its report got lost. If the program dies mid-print,
the job is reported as failed with a "please check the printer" message
instead of being claimed printed.

Printing itself is per operating system:

- **Windows**: a bundled copy of SumatraPDF (`-print-to "<printer>"
  -silent`), because Windows cannot print a PDF to a named printer
  without a dialog on its own.
- **macOS**: CUPS, which macOS ships - `lpstat` lists every installed
  printer, `lp` prints with the configured paper size, and the queue is
  watched until CUPS reports the job completed. A paused or missing
  printer fails with a plain-language reason before anything is claimed
  printed. CUPS "completed" means "handed to the printer", not a paper
  sensor - that is the honest remaining gap on both systems.

## Printing downloads automatically

Settings -> tick the folder option. Choose the browser's download folder
(several folders: separate with `;`) and keep the file name filter
`eBay label*.pdf`. Every new download with a matching name is fitted to the
paper and printed, but only if the PDF's "Creator" field is a known label tool
(`LABEL_CREATORS` in `folder_watcher.py`); otherwise a notification says it was
not printed. Files that were already there when the agent started are
never printed, and nothing is moved. With an empty filter the folder is
treated as labels-only: every PDF is printed and moved to `Gedruckt/`.

## Updates

Windows updates itself (`updater.py`): a minute after start and then every
6 hours it reads the latest GitHub release. If its tag `print-agent-vX.Y.Z` is
newer than `version.py`, it downloads `PrintAgentSetup.exe` next to the running
file, checks it against the SHA-256 GitHub shows for the asset, waits until no
label is printing, swaps the files and starts the new version.

macOS does **not** update itself yet (the app is unsigned, see below);
its menu entry "Nach Updates suchen" opens the download page, and the
Print-Agents page marks outdated programs on both systems. Every program
sends its version (`X-Agent-Version`).

To publish a new version: raise `VERSION` in `version.py`, merge to main
(the two "Build print agent" workflows build the .exe and both .dmgs),
then dispatch the "Release print agent" workflow (it must already be on
`main` - GitHub does not run `workflow_dispatch` workflows that only exist
on a branch) with the tag `print-agent-v<VERSION>`. It builds and attaches
**all four** assets: `NettoDesk-Print-Agent-Setup.exe` (the Windows
installer merchants download), `PrintAgentSetup.exe` (portable fallback,
also the file the self-updater swaps in), `NettoDeskAgent-macOS-arm64.dmg`
and `NettoDeskAgent-macOS-intel.dmg`. The
dashboard's download buttons point at
`releases/download/print-agent-v<VERSION>/<asset>` (pinned tag, never
`releases/latest` - the repo also publishes Flutter releases, and when one
of those became "latest" every download button 404ed), so a release
missing one asset breaks that system's download. Bump the pinned tag in
the dashboard links when a new agent version ships.

## Files

| File               | Purpose |
|--------------------|---------|
| `main.py`          | Entry point - wizard on first run, tray/menu-bar app after that |
| `setup_wizard.py`  | The first-run / "change settings" window, incl. test print |
| `agent_core.py`    | Polling loop, backend HTTP calls, status outbox |
| `label_fit.py`     | Crops a label PDF to the label and fits it to the printer's paper |
| `printing.py`      | Printer list + silent PDF printing per OS + rotation |
| `cups_printing.py` | macOS printing via CUPS (`lp`/`lpstat`), any printer |
| `test_label.py`    | The locally generated test label |
| `tray_icon.py`     | The tray / menu-bar icon and its menu |
| `updater.py`       | Windows self-update from the latest GitHub release |
| `keepalive.py`     | Windows scheduled task that restarts a stopped program |
| `autostart.py`     | Login start: Windows Run key / macOS LaunchAgent |
| `config.py`        | Per-user config folder + atomic, owner-only config file |
| `version.py`       | The program's version (must match the release tag) |
| `vendor/SumatraPDF.exe` | Bundled silent-printing tool, Windows only (not committed - see below) |

## Building

Windows: `vendor/SumatraPDF.exe` isn't committed to git (it's a ~20MB
binary from a third party) - `build.ps1` downloads it automatically if
missing. From inside this folder, in PowerShell:

```powershell
.\build.ps1
```

This produces the portable single file: `dist\PrintAgentSetup.exe`.
`build_installer.ps1` (Inno Setup 6, `installer.iss`) then wraps it into
`dist-installer\NettoDesk-Print-Agent-Setup.exe`, the installer merchants
download: per-user install into `%LOCALAPPDATA%\Programs\NettoDesk
Print-Agent` (no admin prompt, and the self-updater can still replace the
.exe in place), Start menu entry, uninstaller under Windows Settings >
Apps, optional desktop shortcut, autostart on login via the same HKCU Run
value the program itself manages. Pairing/config in
`%APPDATA%\ExpressPrintAgent` is never touched by install, upgrade or
uninstall.

macOS: from inside this folder, on a Mac:

```bash
./build_macos.sh            # architecture of this Mac
./build_macos.sh arm64      # Apple Silicon
./build_macos.sh x86_64     # Intel
```

This produces `dist/NettoDeskAgent-macOS-arm64.dmg` or
`dist/NettoDeskAgent-macOS-intel.dmg`. There is no single file for every
Mac: Pillow and other native dependencies ship single-architecture
wheels only, so a universal2 PyInstaller build fails - we build each
architecture separately and the seller picks their file on the
Print-Agents page (with a short "Apple menu -> About This Mac" note).
Build on a Mac of the same architecture, so the native wheels match.
The GitHub workflow "Build print agent (macOS)" builds both variants
(matrix: `macos-15` for arm64, `macos-15-intel` for x86_64) and runs
the unit tests (`tests/test_agent_macos.py`) first.

## macOS first start (Gatekeeper)

The app is ad-hoc signed only - there is no Apple Developer account yet -
so macOS warns on the very first start that the developer cannot be
verified. The seller instructions (also on the Print-Agents page):
right-click (or Ctrl-click) the program in the Applications folder,
choose "Öffnen", and confirm "Öffnen" once more. After that it starts
normally. Never tell a seller to switch Gatekeeper off entirely; the
clean fix later is a Developer ID signature + notarization
(Apple Developer Program, 99 USD/year).

## Known limitations (honest status)

- **macOS build not yet tried on a real Mac with a real printer.** The
  CUPS layer is unit-tested with faked `lp`/`lpstat`, and CI builds both
  .app variants (arm64 + Intel) and smoke-tests the binaries, but the
  first real test is
  still outstanding: install from the .dmg, Gatekeeper first-open, setup
  window, test print on the seller's own printer, one dashboard label,
  one downloaded eBay label, login restart, quit.
- **"Printed" means the print system finished the job**, on both
  systems: SumatraPDF exited cleanly (Windows) / CUPS reports the job
  completed (macOS). Neither is a paper sensor; a printer that silently
  eats a label can still go unnoticed. The status *report* can no longer
  get lost, though (outbox, see above).
- **macOS has no self-update and no keep-alive restart** yet: if the
  program ends, it comes back at the next login (LaunchAgent), not
  within minutes like the Windows scheduled task.
- **Custom paper sizes** go to CUPS as `Custom.WxHmm`. Most label
  printer drivers accept that; a driver that refuses it makes the job
  fail with CUPS' reason in the dashboard instead of printing wrong.
