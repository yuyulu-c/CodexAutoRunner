[Setup]
AppId=CodexAutoRunner
AppName=CodexAutoRunner
AppVersion=2.0.10
DefaultDirName={localappdata}\Programs\CodexAutoRunner
DefaultGroupName=CodexAutoRunner
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputBaseFilename=CodexAutoRunner-Setup-v2.0.10
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
SetupIconFile=app_icon.ico
UninstallDisplayIcon={app}\CodexAutoRunner.exe
CloseApplications=yes
RestartApplications=no

[Files]
Source: "{#Payload}\*"; DestDir: "{app}"; Excludes: "config.json,accounts_store.json,run.log,auth.json,config.toml,runtime_instances.json,codex_inspect_debug.png,_autostart_once"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\CodexAutoRunner"; Filename: "{app}\CodexAutoRunner.exe"
Name: "{autodesktop}\CodexAutoRunner"; Filename: "{app}\CodexAutoRunner.exe"

[Run]
Filename: "{app}\CodexAutoRunner.exe"; Description: "Launch CodexAutoRunner"; Flags: nowait postinstall skipifsilent
Filename: "{app}\CodexAutoRunner.exe"; Flags: nowait skipifnotsilent
