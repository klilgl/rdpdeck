; RdpDeck Windows installer (Inno Setup 6.7+)
;
; Build prerequisites:
;   * a completed release build in ..\dist + ..\native\runtime
;   * installer\deps\vc_redist.x64.exe (Microsoft VC++ x64 redistributable)
;   * installer\deps\interception\install-interception.exe + interception.dll
;   * installer\deps\rdpwrap\* (RDPWInst.exe, rdpwrap.dll, rdpwrap.ini, ...)
;   * installer\ChineseSimplified.isl
;
; Example:
;   ISCC.exe /DMyAppVersion=2.1.1 /DMySetupBaseName=RdpDeck-Setup-2.1.1beta installer\RdpDeck.iss

#ifndef MyAppVersion
  #define MyAppVersion "2.1.1"
#endif
#ifndef MySetupBaseName
  #define MySetupBaseName "RdpDeck-Setup-2.1.1beta"
#endif
#ifndef ExeSource
  #define ExeSource "..\dist\RdpDeck.exe"
#endif
#ifndef RuntimeDir
  #define RuntimeDir "..\native\runtime"
#endif
#ifndef DocsDir
  #define DocsDir "..\docs"
#endif
#ifndef PatchesDir
  #define PatchesDir "..\patches"
#endif
#ifndef DepsDir
  #define DepsDir "deps"
#endif
#ifndef ReleaseNotesFile
  #define ReleaseNotesFile "..\RELEASE-NOTES-v2.1.1.md"
#endif

[Setup]
AppId={{7C030BCF-D863-483D-99CD-31A69F15F814}
AppName=RdpDeck
AppVersion={#MyAppVersion}
AppVerName=RdpDeck {#MyAppVersion} beta
AppPublisher=RdpDeck
AppPublisherURL=https://github.com/klilgl/rdpdeck
AppSupportURL=https://github.com/klilgl/rdpdeck/issues
AppUpdatesURL=https://github.com/klilgl/rdpdeck/releases
DefaultDirName={autopf}\RdpDeck
DefaultGroupName=RdpDeck
DisableProgramGroupPage=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\releases
OutputBaseFilename={#MySetupBaseName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
UninstallDisplayIcon={app}\RdpDeck.exe
SetupLogging=yes

[Languages]
Name: "chinesesimplified"; MessagesFile: "ChineseSimplified.isl"

[Tasks]
Name: "installrdpwrap"; Description: "安装 RDPWrap 多会话组件（仅在缺失时）"; GroupDescription: "依赖组件："; Flags: checkedonce
Name: "installinterception"; Description: "安装 Interception 输入驱动（仅在缺失时，安装后需重启）"; GroupDescription: "依赖组件："; Flags: checkedonce
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#ExeSource}"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#RuntimeDir}\*"; DestDir: "{app}\native\runtime"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#DocsDir}\*"; DestDir: "{app}\docs"; Excludes: "__pycache__,*.pyc"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#PatchesDir}\*"; DestDir: "{app}\patches"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\INSTALL.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE.LGPLv3"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE.Apache-2.0"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\NOTICES.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\COMPLIANCE.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#ReleaseNotesFile}"; DestDir: "{app}"; Flags: ignoreversion

; Dependency installers are extracted only while Setup runs.
Source: "{#DepsDir}\vc_redist.x64.exe"; DestDir: "{tmp}"; Flags: deleteafterinstall
Source: "{#DepsDir}\interception\install-interception.exe"; DestDir: "{tmp}\interception"; Flags: deleteafterinstall
Source: "{#DepsDir}\interception\interception.dll"; DestDir: "{tmp}\interception"; Flags: deleteafterinstall
Source: "{#DepsDir}\interception\LGPL-3.0.txt"; DestDir: "{app}\docs\licenses"; DestName: "Interception-LGPL-3.0.txt"; Flags: ignoreversion
Source: "{#DepsDir}\rdpwrap\*"; DestDir: "{commonpf64}\RDP Wrapper"; Check: ShouldInstallRdpWrap; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\RdpDeck"; Filename: "{app}\RdpDeck.exe"; WorkingDir: "{app}"; Comment: "RdpDeck RDP 子系统管理器"
Name: "{group}\卸载 RdpDeck"; Filename: "{uninstallexe}"
Name: "{autodesktop}\RdpDeck"; Filename: "{app}\RdpDeck.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\RdpDeck.exe"; Description: "启动 RdpDeck"; Flags: nowait postinstall skipifsilent

[Code]
var
  g_InstallRdpWrap: Boolean;
  g_InstallInterception: Boolean;
  g_InstallVCRedist: Boolean;
  g_NeedRestart: Boolean;

function VCRedistInstalled: Boolean;
var
  Installed: Cardinal;
begin
  Result := RegQueryDWordValue(HKLM64,
    'SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64',
    'Installed', Installed) and (Installed = 1);
end;

function RDPWrapInstalled: Boolean;
var
  ServiceDll: String;
begin
  Result := FileExists(ExpandConstant('{commonpf64}\RDP Wrapper\rdpwrap.dll'));
  if not Result then
    Exit;
  Result := RegQueryStringValue(HKLM64,
    'SYSTEM\CurrentControlSet\Services\TermService\Parameters',
    'ServiceDll', ServiceDll) and
    (Pos('rdpwrap.dll', LowerCase(ServiceDll)) > 0);
end;

function InterceptionInstalled: Boolean;
begin
  Result :=
    FileExists(ExpandConstant('{sys}\drivers\keyboard.sys')) and
    FileExists(ExpandConstant('{sys}\drivers\mouse.sys')) and
    RegKeyExists(HKLM, 'SYSTEM\CurrentControlSet\Services\keyboard') and
    RegKeyExists(HKLM, 'SYSTEM\CurrentControlSet\Services\mouse') and
    FileExists(ExpandConstant('{%PUBLIC}\RdpDeck\interception.dll'));
end;

function ShouldInstallRdpWrap: Boolean;
begin
  Result := g_InstallRdpWrap;
end;

function NeedRestart: Boolean;
begin
  Result := g_NeedRestart;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Code: Integer;
  OldStatus: String;
begin
  if CurStep <> ssPostInstall then
    Exit;

  OldStatus := WizardForm.StatusLabel.Caption;

  if g_InstallVCRedist then
  begin
    WizardForm.StatusLabel.Caption := '正在安装 Microsoft Visual C++ 运行库...';
    if not Exec(ExpandConstant('{tmp}\vc_redist.x64.exe'),
      '/install /quiet /norestart', '', SW_HIDE,
      ewWaitUntilTerminated, Code) then
    begin
      MsgBox('无法启动 VC++ 运行库安装程序。', mbError, MB_OK);
    end
    else if (Code <> 0) and (Code <> 3010) and (Code <> 1641) then
    begin
      MsgBox('VC++ 运行库安装失败，退出码：' + IntToStr(Code) +
        Chr(13) + Chr(10) + Chr(13) + Chr(10) +
        '请手动安装 Microsoft Visual C++ Redistributable x64。',
        mbError, MB_OK);
    end;
    if (Code = 3010) or (Code = 1641) then
      g_NeedRestart := True;
  end;

  if g_InstallRdpWrap then
  begin
    WizardForm.StatusLabel.Caption := '正在安装 RDPWrap 多会话组件...';
    if not Exec(ExpandConstant('{commonpf64}\RDP Wrapper\RDPWInst.exe'),
      '-i', ExpandConstant('{commonpf64}\RDP Wrapper'), SW_HIDE,
      ewWaitUntilTerminated, Code) then
      MsgBox('无法启动 RDPWrap 安装程序。', mbError, MB_OK)
    else if not RDPWrapInstalled then
      MsgBox('RDPWrap 安装未完成（退出码：' + IntToStr(Code) +
        '）。' + #13#10#13#10 +
        '可能是本机 termsrv.dll 版本暂不受 rdpwrap.ini 支持。请查看 RDPWrap 日志或手动运行 RDPWInst.exe。',
        mbError, MB_OK);
    if RDPWrapInstalled then
      g_NeedRestart := True;
  end;

  if g_InstallInterception then
  begin
    WizardForm.StatusLabel.Caption := '正在安装 Interception 输入驱动...';
    if not ForceDirectories(ExpandConstant('{%PUBLIC}\RdpDeck')) then
      MsgBox('无法创建 C:\Users\Public\RdpDeck 目录。', mbError, MB_OK)
    else if not FileCopy(ExpandConstant('{tmp}\interception\interception.dll'),
      ExpandConstant('{%PUBLIC}\RdpDeck\interception.dll'), False) then
      MsgBox('无法释放 interception.dll 到 C:\Users\Public\RdpDeck。', mbError, MB_OK);
    if not Exec(ExpandConstant('{tmp}\interception\install-interception.exe'),
      '/install', '', SW_HIDE, ewWaitUntilTerminated, Code) then
      MsgBox('无法启动 Interception 安装程序。', mbError, MB_OK)
    else if not InterceptionInstalled then
      MsgBox('Interception 驱动安装未完成（退出码：' + IntToStr(Code) +
        '）。请查看安装日志或手动运行 install-interception.exe /install。',
        mbError, MB_OK);
    if InterceptionInstalled then
      g_NeedRestart := True;
  end;

  WizardForm.StatusLabel.Caption := OldStatus;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  g_InstallVCRedist := not VCRedistInstalled;
  g_InstallRdpWrap := WizardIsTaskSelected('installrdpwrap') and
    (not RDPWrapInstalled);
  g_InstallInterception := WizardIsTaskSelected('installinterception') and
    (not InterceptionInstalled);
  g_NeedRestart := g_InstallVCRedist or g_InstallRdpWrap or
    g_InstallInterception;
end;

function UpdateReadyMemo(Space, NewLine, MemoUserInfoInfo, MemoDirInfo,
  MemoTypeInfo, MemoComponentsInfo, MemoGroupInfo, MemoTasksInfo: String): String;
var
  S: String;
begin
  S := '';
  if MemoUserInfoInfo <> '' then S := S + MemoUserInfoInfo + NewLine;
  if MemoDirInfo <> '' then S := S + MemoDirInfo + NewLine;
  if MemoTypeInfo <> '' then S := S + MemoTypeInfo + NewLine;
  if MemoComponentsInfo <> '' then S := S + MemoComponentsInfo + NewLine;
  if MemoGroupInfo <> '' then S := S + MemoGroupInfo + NewLine;
  if MemoTasksInfo <> '' then S := S + MemoTasksInfo + NewLine;

  S := S + NewLine + '依赖检查：' + NewLine;
  if VCRedistInstalled then
    S := S + Space + 'Visual C++ 运行库：已安装，将跳过' + NewLine
  else
    S := S + Space + 'Visual C++ 运行库：将自动安装' + NewLine;

  if RDPWrapInstalled then
    S := S + Space + 'RDPWrap：已安装，将跳过' + NewLine
  else if WizardIsTaskSelected('installrdpwrap') then
  begin
    S := S + Space + 'RDPWrap：将安装（需要管理员权限，会修改 termsrv.dll）' + NewLine;
    S := S + Space + '注意：RDPWrap 可能违反 Microsoft EULA，请自行评估风险。' + NewLine;
  end
  else
    S := S + Space + 'RDPWrap：未安装，已跳过（多会话可能不可用）' + NewLine;

  if InterceptionInstalled then
    S := S + Space + 'Interception：已安装，将跳过' + NewLine
  else if WizardIsTaskSelected('installinterception') then
  begin
    S := S + Space + 'Interception：将安装（安装后需要重启）' + NewLine;
    S := S + Space + '非商业用途按 LGPLv3 提供；商业用途需另行取得上游商业许可。' + NewLine;
  end
  else
    S := S + Space + 'Interception：未安装，已跳过（脚本回退到 SendInput）' + NewLine;

  Result := S;
end;
