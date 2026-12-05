; Parameters are supplied by build.ps1 after the application signature is verified.
[Setup]
AppId={{F058647C-B5C1-4454-82B0-A70E6549911F}
AppName=食材价格核查
AppVersion={#AppVersion}
AppPublisher={#PUBLISHER}
AppPublisherURL=https://github.com/ywyz/Invoice-recognition-and-conversion
VersionInfoCompany={#PUBLISHER}
VersionInfoCopyright={#COPYRIGHT}
VersionInfoVersion={#AppVersion}.0
VersionInfoProductVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\InvoiceAudit
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDirectory}
OutputBaseFilename=InvoiceSetup
UninstallDisplayIcon={app}\InvoiceAudit.exe
WizardStyle=modern
Compression=lzma2/fast
SolidCompression=yes
CloseApplications=yes
RestartApplications=no
; Sign temporary setup copies and the uninstaller along with the outer package.
SignTool=release
SignedUninstaller=yes

[Files]
Source: "{#BundleDirectory}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\食材价格核查"; Filename: "{app}\InvoiceAudit.exe"
Name: "{autodesktop}\食材价格核查"; Filename: "{app}\InvoiceAudit.exe"; WorkingDir: "{app}"

[Run]
Filename: "{app}\InvoiceAudit.exe"; Description: "启动食材价格核查"; Flags: nowait postinstall skipifsilent
