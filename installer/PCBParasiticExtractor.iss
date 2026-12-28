; Inno Setup script for PCB Parasitic Extractor (Inno Setup 6, https://jrsoftware.org/isinfo.php).
; Build:  ISCC.exe /DAppVersion=1.0.0 installer\PCBParasiticExtractor.iss   -> dist\PCBParasiticExtractor-<v>-Setup.exe
; The GitHub workflow .github/workflows/release.yml builds it for every tag v* and attaches it to the release,
; where Help > Check for Updates finds it.
;
; What the installer does: copies the application (per user, no administrator rights), finds Python >= 3.11,
; makes a private Python environment (.venv) with the packages of requirements.txt (needs the internet, a few
; minutes), and makes the Start menu and desktop icons. Elmer and ParaView are checked, not installed.

#define AppName "PCB Parasitic Extractor"
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{8F3B5C1E-4A2D-4E7B-9C61-2B7E5D0A9F14}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=PCB Parasitic Extractor project
AppPublisherURL=https://github.com/florinadrian-moraru/PCBParasiticExtractor
AppUpdatesURL=https://github.com/florinadrian-moraru/PCBParasiticExtractor/releases
DefaultDirName={localappdata}\Programs\PCBParasiticExtractor
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=PCBParasiticExtractor-{#AppVersion}-Setup
SetupIconFile=app.ico
UninstallDisplayIcon={app}\installer\app.ico
UninstallDisplayName={#AppName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Tasks]
Name: "desktopicon"; Description: "Create a desktop icon"; GroupDescription: "Icons:"

[Files]
Source: "..\main.py"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\requirements.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\USER_GUIDE.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\USER_GUIDE.pdf"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist
Source: "..\docs\images\*.png"; DestDir: "{app}\docs\images"; Flags: ignoreversion
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist
Source: "..\version.json"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist
Source: "..\app\*.py"; DestDir: "{app}\app"; Flags: ignoreversion
Source: "..\app\icon.png"; DestDir: "{app}\app"; Flags: ignoreversion
Source: "..\tools\*.py"; DestDir: "{app}\tools"; Flags: ignoreversion skipifsourcedoesntexist
Source: "app.ico"; DestDir: "{app}\installer"; Flags: ignoreversion
Source: "setup_env.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\.venv\Scripts\pythonw.exe"; Parameters: """{app}\main.py"""; WorkingDir: "{app}"; IconFilename: "{app}\installer\app.ico"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\.venv\Scripts\pythonw.exe"; Parameters: """{app}\main.py"""; WorkingDir: "{app}"; IconFilename: "{app}\installer\app.ico"; Tasks: desktopicon

[Run]
Filename: "{app}\.venv\Scripts\pythonw.exe"; Parameters: """{app}\main.py"""; WorkingDir: "{app}"; Description: "Start {#AppName}"; Flags: postinstall nowait skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\.venv"
Type: filesandordirs; Name: "{app}\app\__pycache__"
Type: filesandordirs; Name: "{app}\tools\__pycache__"
Type: files; Name: "{app}\installer\setup_env.log"

[Code]
var
  PyExe: string;

{ Python >= 3.11 from the PEP 514 registry entries (python.org installers write them), newest first }
function VersionOf(Key: string; var Major, Minor: Integer): Boolean;
var
  P: Integer;
  Rest: string;
begin
  Result := False;
  P := Pos('.', Key);
  if P = 0 then Exit;
  Major := StrToIntDef(Copy(Key, 1, P - 1), 0);
  Rest := Copy(Key, P + 1, 10);
  P := Pos('-', Rest);
  if P > 0 then Exit;                     { 3.12-32: a 32-bit Python, not usable }
  Minor := StrToIntDef(Rest, -1);
  Result := (Major = 3) and (Minor >= 11);
end;

function FindPythonIn(Root: Integer; var Best: Integer): string;
var
  Keys: TArrayOfString;
  I, Major, Minor: Integer;
  Exe, Dir: string;
begin
  Result := '';
  if not RegGetSubkeyNames(Root, 'Software\Python\PythonCore', Keys) then Exit;
  for I := 0 to GetArrayLength(Keys) - 1 do
    if VersionOf(Keys[I], Major, Minor) and (Minor > Best) then
    begin
      Exe := '';
      if not RegQueryStringValue(Root, 'Software\Python\PythonCore\' + Keys[I] + '\InstallPath', 'ExecutablePath', Exe) then
        if RegQueryStringValue(Root, 'Software\Python\PythonCore\' + Keys[I] + '\InstallPath', '', Dir) then
          Exe := AddBackslash(Dir) + 'python.exe';
      if (Exe <> '') and FileExists(Exe) then
      begin
        Result := Exe;
        Best := Minor;
      end;
    end;
end;

function FindPython(): string;
var
  Best: Integer;
  R: string;
begin
  Best := 10;
  Result := FindPythonIn(HKEY_CURRENT_USER, Best);
  R := FindPythonIn(HKEY_LOCAL_MACHINE, Best);
  if R <> '' then Result := R;
end;

function AnyDir(Pattern: string): Boolean;
var
  F: TFindRec;
begin
  Result := FindFirst(Pattern, F);
  if Result then FindClose(F);
end;

function InitializeSetup(): Boolean;
var
  Missing: string;
begin
  Result := True;
  PyExe := FindPython();
  if PyExe = '' then
  begin
    MsgBox('Python 3.11 or newer (64-bit) is needed and was not found.' + #13#10#13#10 +
           'Install it from https://www.python.org/downloads/ (tick "Add python.exe to PATH" is not needed), ' +
           'then run this setup again.', mbCriticalError, MB_OK);
    Result := False;
    Exit;
  end;
  Missing := '';
  if not AnyDir(ExpandConstant('{commonpf64}\Elmer*')) and not AnyDir(ExpandConstant('{commonpf32}\Elmer*')) then
    Missing := Missing + '  - Elmer (capacitance and board temperature): https://www.elmerfem.org' + #13#10;
  if not AnyDir(ExpandConstant('{commonpf64}\ParaView*')) then
    Missing := Missing + '  - ParaView (3-D field maps): https://www.paraview.org/download/' + #13#10;
  if Missing <> '' then
    Result := MsgBox('Python found: ' + PyExe + #13#10#13#10 + 'Not found (needed for some features, install them any time):' + #13#10 +
                     Missing + #13#10 + 'Continue the installation?', mbConfirmation, MB_YESNO) = IDYES;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Code: Integer;
begin
  if CurStep = ssPostInstall then
  begin
    WizardForm.StatusLabel.Caption := 'Installing the Python packages (a few minutes, needs the internet)...';
    if not Exec('powershell.exe', '-NoProfile -ExecutionPolicy Bypass -File "' + ExpandConstant('{app}\installer\setup_env.ps1') +
                '" -AppDir "' + ExpandConstant('{app}') + '" -Python "' + PyExe + '"', '', SW_SHOW, ewWaitUntilTerminated, Code)
       or (Code <> 0) then
      MsgBox('The Python packages could not be installed (code ' + IntToStr(Code) + '). The log is ' +
             ExpandConstant('{app}\installer\setup_env.log') + '. Check the internet connection and run the setup again.',
             mbError, MB_OK);
  end;
end;
