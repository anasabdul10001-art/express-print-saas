; NettoDesk Print-Agent - Windows installer (Inno Setup 6).
;
; Built by build_installer.ps1 (locally or in GitHub Actions) after build.ps1
; produced dist\PrintAgentSetup.exe, the portable one-file program. This
; script wraps that same program in a real installer so merchants find it
; like any other program: Start menu entry, entry under Windows
; Settings > Apps (with uninstaller), optional desktop shortcut and
; autostart on login.
;
; Deliberately a PER-USER install (PrivilegesRequired=lowest, into
; %LOCALAPPDATA%\Programs\...), not Program Files:
;   - no admin prompt for the merchant,
;   - the program's self-updater (updater.py) replaces its own .exe in
;     place, which needs a user-writable folder,
;   - config/pairing already lives per-user in
;     %APPDATA%\ExpressPrintAgent\config.json (config.py), so installing,
;     upgrading and even uninstalling never touch the pairing - a
;     reinstall picks the existing printer/agent straight back up.
;
; Version: build_installer.ps1 passes /DAppVersion=<version.py VERSION>;
; the fallback below only matters when compiling this file by hand.

#ifndef AppVersion
  #define AppVersion "1.4.0"
#endif
#ifndef SourceExe
  #define SourceExe "dist\PrintAgentSetup.exe"
#endif

#define AppName "NettoDesk Print-Agent"
#define AppExeName "NettoDesk Print-Agent.exe"
#define AppPublisher "NettoDesk"
#define AppURL "https://express-print-saas.onrender.com"

[Setup]
; Fixed AppId: upgrades and the uninstall entry key off this GUID.
; Never change it, or Windows will treat a new version as a second program.
AppId={{CB8EF2E7-0C6F-41AD-90F4-3537DC96C655}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL={#AppURL}
AppSupportURL={#AppURL}
AppUpdatesURL={#AppURL}
VersionInfoVersion={#AppVersion}
VersionInfoProductName={#AppName}
VersionInfoCompany={#AppPublisher}
DefaultDirName={localappdata}\Programs\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=dist-installer
OutputBaseFilename=NettoDesk-Print-Agent-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
; Close a running agent before replacing its .exe (upgrade), but do not
; let Restart Manager relaunch it - the [Run] entry below starts the new
; version once, which also re-registers autostart/keepalive on its path.
CloseApplications=yes
RestartApplications=no
UninstallDisplayName={#AppName}
UninstallDisplayIcon={app}\{#AppExeName}

[Languages]
Name: "german"; MessagesFile: "compiler:Languages\German.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "autostart"; Description: "{cm:AutostartTask}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[CustomMessages]
german.AutostartTask=Bei der Windows-Anmeldung automatisch starten (empfohlen)
german.LaunchAfterInstall=NettoDesk Print-Agent jetzt starten
english.AutostartTask=Start automatically when signing in to Windows (recommended)
english.LaunchAfterInstall=Start NettoDesk Print-Agent now

[Files]
; The portable one-file program, installed under its proper program name.
; ignoreversion: always replace on upgrade (the self-updater may already
; have swapped in a newer build with the same file version).
Source: "{#SourceExe}"; DestDir: "{app}"; DestName: "{#AppExeName}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"
Name: "{group}\{cm:UninstallProgram,{#AppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Registry]
; Same HKCU Run value the program itself manages (autostart.py:
; VALUE_NAME "ExpressPrintAgent"), so the in-program autostart setting and
; the installer never fight: whichever wrote last wins, and turning
; autostart off in the program removes exactly this value.
; uninsdeletevalue: uninstalling takes the autostart entry with it.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; \
    ValueType: string; ValueName: "ExpressPrintAgent"; \
    ValueData: """{app}\{#AppExeName}"""; \
    Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\{#AppExeName}"; Description: "{cm:LaunchAfterInstall}"; \
    Flags: nowait postinstall skipifsilent

[UninstallRun]
; The keepalive scheduled task ("NettoDesk Agent", keepalive.py) points at
; the installed .exe; remove it so nothing tries to start a deleted file.
; The pairing/config in %APPDATA%\ExpressPrintAgent is deliberately KEPT:
; reinstalling later must not force the merchant to pair again.
Filename: "{sys}\schtasks.exe"; Parameters: "/Delete /TN ""NettoDesk Agent"" /F"; \
    Flags: runhidden; RunOnceId: "DeleteKeepaliveTask"
