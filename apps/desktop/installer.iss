; Windows installer. Installs for the current user, so no administrator is needed.
[Setup]
AppName=Peter
AppVersion={#Version}
AppPublisher=Naik AI
DefaultDirName={localappdata}\Programs\Peter
DefaultGroupName=Peter
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputBaseFilename=Peter-windows-setup
Compression=lzma2
SolidCompression=yes
[Files]
Source: "dist\Peter\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion
[Icons]
Name: "{group}\Peter"; Filename: "{app}\Peter.exe"
Name: "{userdesktop}\Peter"; Filename: "{app}\Peter.exe"
[Run]
Filename: "{app}\Peter.exe"; Description: "Open Peter"; Flags: nowait postinstall skipifsilent
