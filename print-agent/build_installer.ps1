# Builds dist-installer\NettoDesk-Print-Agent-Setup.exe (Inno Setup) around
# the portable program from build.ps1. Run from inside the print-agent
# folder in PowerShell, after .\build.ps1:
#
#   .\build_installer.ps1
#
# The installer is what merchants download: Start menu entry, entry under
# Windows Settings > Apps with uninstaller, autostart on login. The
# portable dist\PrintAgentSetup.exe stays as the fallback download and as
# the file the program's self-updater swaps in (updater.py), so both are
# published with every release.

$ErrorActionPreference = "Stop"

if (-not (Test-Path "dist\PrintAgentSetup.exe")) {
    throw "dist\PrintAgentSetup.exe is missing - run .\build.ps1 first."
}

# Version comes from version.py, the same source the release tag
# (print-agent-v<VERSION>) and the self-updater compare against.
$versionLine = Select-String -Path "version.py" -Pattern 'VERSION\s*=\s*"([^"]+)"' |
    Select-Object -First 1
if (-not $versionLine) { throw "VERSION not found in version.py" }
$version = $versionLine.Matches[0].Groups[1].Value

# Find the Inno Setup compiler; install it via Chocolatey if absent
# (GitHub's windows-latest image already ships Inno Setup 6).
$iscc = Get-Command "ISCC.exe" -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty Source
if (-not $iscc) {
    foreach ($candidate in @(
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
    )) {
        if (Test-Path $candidate) { $iscc = $candidate; break }
    }
}
if (-not $iscc) {
    Write-Host "Inno Setup not found - installing via Chocolatey..."
    choco install innosetup -y --no-progress
    if ($LASTEXITCODE -ne 0) { throw "choco install innosetup failed" }
    $iscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
    if (-not (Test-Path $iscc)) { throw "ISCC.exe still not found after install" }
}

& $iscc "/DAppVersion=$version" "installer.iss"
if ($LASTEXITCODE -ne 0) { throw "Inno Setup compilation failed" }

Write-Host ""
Write-Host "Done. The installer is at dist-installer\NettoDesk-Print-Agent-Setup.exe (version $version)"
