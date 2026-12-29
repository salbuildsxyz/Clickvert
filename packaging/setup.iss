[Setup]
AppId=Clickvert
AppName=Clickvert
AppVersion=1.0.0
AppPublisher=Clickvert contributors
AppPublisherURL=https://github.com/salbuildsxyz/Clickvert
DefaultDirName={localappdata}\Programs\Clickvert
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
DisableProgramGroupPage=yes
WizardStyle=modern
SetupIconFile=..\build\clickvert.ico
UninstallDisplayIcon={app}\Clickvert.exe
OutputDir=..\dist
OutputBaseFilename=Clickvert-Setup-1.0.0-x64
ArchiveExtraction=full
Compression=lzma2/fast
InfoBeforeFile=setup.txt
ChangesAssociations=yes

[Files]
Source: "..\dist\Clickvert.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\dist\NOTICES.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip"; DestDir: "{tmp}"; DestName: "ffmpeg.zip"; ExternalSize: 119467219; Hash: b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd; Flags: external download ignoreversion deleteafterinstall
Source: "{tmp}\ffmpeg.zip"; DestDir: "{app}"; Flags: external extractarchive recursesubdirs ignoreversion

[UninstallRun]
Filename: "{app}\Clickvert.exe"; Parameters: "uninstall"; Flags: runhidden waituntilterminated; RunOnceId: "ClickvertMenu"

[Code]
procedure CurStepChanged(CurStep: TSetupStep);
var
  ResultCode: Integer;
begin
  if CurStep = ssPostInstall then
  begin
    if not Exec(ExpandConstant('{app}\Clickvert.exe'), 'install', '', SW_HIDE,
                ewWaitUntilTerminated, ResultCode) or (ResultCode <> 0) then
      RaiseException('Clickvert could not register its File Explorer menu.');
  end;
end;
