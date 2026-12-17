; NovaFetch installer — Inno Setup 6.
;
; Build the bundle first (build-windows.bat -> dist\NovaFetch\), then:
;   ISCC.exe packaging\installer.iss
; Output: dist-release\NovaFetch-<version>-setup.exe
; CI overrides the version: ISCC /DMyAppVersion=1.0.0 installer.iss
; (keep the default in sync with novafetch.__version__).
;
; Installs per-machine (Program Files) or per-user — the wizard
; asks (PrivilegesRequiredOverridesAllowed). Native-messaging host
; registration is always per-user (HKCU), matching how Chrome/
; Edge/Firefox look hosts up for the signed-in user.

#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif
#define MyAppName "NovaFetch"
#define MyAppPublisher "NovaFetch"
#define MyAppExeName "NovaFetch.exe"
#define HostName "com.novafetch.host"
; ID derived from the pinned "key" in extension\manifest.json.
#define ChromeExtensionId "jbmnjmmjahnfelflafncfecgmiiebpdf"
#define FirefoxExtensionId "novafetch@novafetch.local"

[Setup]
AppId={{0B0FF5F3-E972-47A6-9A30-9F8E447A7461}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
LicenseFile=..\LICENSE
OutputDir=..\dist-release
OutputBaseFilename=NovaFetch-{#MyAppVersion}-setup
SetupIconFile=icons\novafetch.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
; Signing (optional, needs a code-signing certificate):
; SignTool=signtool sign /fd SHA256 /a /t http://timestamp.digicert.com $f
; SignedUninstaller=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked
Name: "startup"; Description: "Start NovaFetch when Windows starts"; GroupDescription: "Startup:"; Flags: unchecked

[Files]
; The whole PyInstaller one-folder bundle (exes + _internal).
Source: "..\dist\NovaFetch\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; Browser extension at a stable path next to the exe (the user
; loads it unpacked from here; do not move the install folder).
Source: "..\extension\*"; DestDir: "{app}\extension"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\START-HERE-AR.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\CHANGELOG.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\NovaFetch CLI"; Filename: "{app}\novafetch-cli.exe"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
; Run at startup (per-user; removed on uninstall).
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "NovaFetch"; ValueData: """{app}\{#MyAppExeName}"""; Flags: uninsdeletevalue; Tasks: startup
; Native-messaging hosts. Manifest files are written by [Code]
; below (their JSON contains the install path); these keys tell
; each browser where to find them. uninsdeletekey removes them.
Root: HKCU; Subkey: "Software\Google\Chrome\NativeMessagingHosts\{#HostName}"; ValueType: string; ValueName: ""; ValueData: "{app}\native-host\{#HostName}.chrome.json"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Microsoft\Edge\NativeMessagingHosts\{#HostName}"; ValueType: string; ValueName: ""; ValueData: "{app}\native-host\{#HostName}.edge.json"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Mozilla\NativeMessagingHosts\{#HostName}"; ValueType: string; ValueName: ""; ValueData: "{app}\native-host\{#HostName}.firefox.json"; Flags: uninsdeletekey

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent

[Code]
function JsonEscapePath(Path: String): String;
begin
  StringChangeEx(Path, '\', '\\', True);
  Result := Path;
end;

procedure WriteHostManifest(FileName, BrowserField: String);
var
  Dir, Content: String;
begin
  Dir := ExpandConstant('{app}\native-host');
  ForceDirectories(Dir);
  Content :=
    '{' + #13#10 +
    '  "name": "{#HostName}",' + #13#10 +
    '  "description": "NovaFetch download manager native host",' + #13#10 +
    '  "path": "' + JsonEscapePath(ExpandConstant('{app}\novafetch-host.exe')) + '",' + #13#10 +
    '  "type": "stdio",' + #13#10 +
    '  ' + BrowserField + #13#10 +
    '}' + #13#10;
  SaveStringToFile(Dir + '\' + FileName, Content, False);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    WriteHostManifest('{#HostName}.chrome.json',
      '"allowed_origins": ["chrome-extension://{#ChromeExtensionId}/"]');
    WriteHostManifest('{#HostName}.edge.json',
      '"allowed_origins": ["chrome-extension://{#ChromeExtensionId}/"]');
    WriteHostManifest('{#HostName}.firefox.json',
      '"allowed_extensions": ["{#FirefoxExtensionId}"]');
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
begin
  { User data (download list, settings) in %LOCALAPPDATA%\NovaFetch
    is kept by default; only delete it on an explicit Yes. }
  if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{localappdata}\NovaFetch');
    if DirExists(DataDir) then
    begin
      if MsgBox(
        'Remove your NovaFetch data as well (download list and settings in ' +
        DataDir + ')?' + #13#10 + #13#10 +
        'Choose No to keep it for a future reinstall.',
        mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(DataDir, True, True, True);
    end;
  end;
end;
