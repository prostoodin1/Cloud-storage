#ifndef AppVersion
  #error AppVersion must be supplied by build-installer.ps1
#endif
#ifndef BundleDir
  #error BundleDir must be supplied by build-installer.ps1
#endif
#ifndef ZrokBinary
  #error ZrokBinary must be supplied by build-installer.ps1
#endif

[Setup]
AppId={{E922D42D-EC50-4BE4-9846-9A2F425873D8}
AppName=Cloud Storage
AppVersion={#AppVersion}
AppPublisher=Cloud Storage
DefaultDirName={localappdata}\Programs\CloudStorageFresh
DefaultGroupName=Cloud Storage
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
DisableProgramGroupPage=yes
DisableDirPage=no
UsePreviousAppDir=yes
UsePreviousTasks=yes
UsePreviousSetupType=yes
CloseApplications=no
RestartApplications=no
UninstallDisplayIcon={app}\versions\{#AppVersion}\CloudStorage.exe
OutputDir=..\dist
OutputBaseFilename=CloudStorage-Setup-{#AppVersion}
Compression=lzma2/fast
SolidCompression=yes
InfoBeforeFile=INSTALL-NOTES.txt

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Types]
Name: "recommended"; Description: "Рекомендуемая — сервер, панель и zrok2"
Name: "local"; Description: "Локальная — сервер и панель"
Name: "custom"; Description: "Выбрать компоненты"; Flags: iscustom

[Components]
Name: "server"; Description: "Сервер и терминальная панель — обязательные компоненты"; Types: recommended local custom; Flags: fixed
Name: "zrok"; Description: "zrok2 — подключение извне через настроенный публичный шлюз"; Types: recommended

[Tasks]
Name: "desktopicon"; Description: "Создать ярлык на рабочем столе"; Flags: unchecked
Name: "panelautostart"; Description: "Открывать панель при входе в Windows (сервер запускается отдельно)"; Flags: unchecked

[Files]
Source: "{#BundleDir}\*"; DestDir: "{app}"; Excludes: "components\*"; Flags: onlyifdoesntexist recursesubdirs createallsubdirs; Components: server
Source: "{#BundleDir}\*"; DestDir: "{app}\versions\{#AppVersion}"; Excludes: "components\*"; Flags: ignoreversion recursesubdirs createallsubdirs; Components: server
Source: "{#ZrokBinary}"; DestDir: "{app}\versions\{#AppVersion}\components"; DestName: "zrok2.exe"; Flags: ignoreversion; Components: zrok
Source: "..\fresh_storage\zrok-LICENSE.txt"; DestDir: "{app}\versions\{#AppVersion}\components"; Flags: ignoreversion; Components: zrok
Source: "INSTALL-NOTES.txt"; DestDir: "{app}\versions\{#AppVersion}"; Flags: ignoreversion
Source: "installation.json"; DestDir: "{app}"; DestName: ".installation.json"; Flags: onlyifdoesntexist
Source: "..\build\current.json"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\Cloud Storage"; Filename: "{app}\CloudStorage.exe"; WorkingDir: "{localappdata}\CloudStorageFresh"
Name: "{autodesktop}\Cloud Storage"; Filename: "{app}\CloudStorage.exe"; WorkingDir: "{localappdata}\CloudStorageFresh"; Tasks: desktopicon

[Dirs]
Name: "{localappdata}\CloudStorageFresh"; Flags: uninsneveruninstall

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "CloudStorageFreshPanel"; ValueData: """{app}\CloudStorage.exe"""; Tasks: panelautostart; Flags: uninsdeletevalue
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueName: "CloudStorageFreshPanel"; Tasks: not panelautostart; Flags: deletevalue

[Run]
Filename: "{app}\CloudStorage.exe"; Description: "Открыть панель Cloud Storage"; Flags: postinstall nowait skipifsilent

; There is intentionally no deletion of server state, user files, or prior version folders.
