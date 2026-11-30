#ifndef BuildDir
  #error BuildDir is required
#endif
#ifndef OutputDir
  #error OutputDir is required
#endif
#ifndef Role
  #error Role is required
#endif
#ifndef AppExe
  #error AppExe is required
#endif
#if Role == "pos"
  #define AppTitle "Kiosmico POS"
  #define AppFolder "POS"
  #define SetupName "Kiosmico-windows-setup"
  #define AppGuid "com.facundohernandez.intrashop.pos"
#else
  #define AppTitle "IntraShop Server"
  #define AppFolder "Server"
  #define SetupName "IntraShopServer-windows-setup"
  #define AppGuid "com.facundohernandez.intrashop.server"
#endif

[Setup]
AppId={#AppGuid}
AppName={#AppTitle}
AppVersion=0.1.0
AppPublisher=IntraShop
DefaultDirName={localappdata}\IntraShop\{#AppFolder}
DefaultGroupName=IntraShop
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename={#SetupName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
UninstallDisplayIcon={app}\{#AppExe}
DisableProgramGroupPage=yes
DisableDirPage=auto

[Languages]
Name: "spanish"; MessagesFile: "compiler:Languages\Spanish.isl"

[Tasks]
Name: "desktopicon"; Description: "Crear acceso directo en el escritorio"; Flags: unchecked

[Files]
Source: "{#BuildDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\IntraShop\{#AppTitle}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"
Name: "{userdesktop}\{#AppTitle}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; Description: "Abrir {#AppTitle}"; Flags: nowait postinstall skipifsilent

; Never add a wildcard UninstallDelete directive. Database, QR configuration,
; certificates and other runtime-created data must remain after uninstall.
