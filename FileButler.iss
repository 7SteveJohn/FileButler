; FileButler 安装脚本（Inno Setup 6）
;
; 前置步骤：
;   1. .\.venv\Scripts\python.exe scripts\build_v2_portable.py
;      （构建前端 + Rust 原生主程序/USN 服务 + 瘦身 Python Sidecar，组装到 dist\FileButler-v2\）
; 编译安装器：
;   "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" FileButler.iss
;   注意 Inno 可能是 per-user 安装，别只查 Program Files
; 产物：installer\FileButler-Setup-<版本>.exe
;
; 版本号需与 backend/__init__.py 的 __version__ 手工同步

#define MyAppName "FileButler"
#define MyAppVersion "2.0.0"
#define MyAppExeName "FileButler.exe"

; v2.0.0 便携组装目录；可用 ISCC /DSourceDir="dist\FileButler-v2" 覆盖。
#ifndef SourceDir
#define SourceDir "dist\FileButler-v2"
#endif

[Setup]
AppId={{7F3A2B4C-5D6E-4F8A-9B0C-1D2E3F4A5B6C}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher=FileButler
DefaultDirName={autopf}\FileButler
DefaultGroupName=FileButler
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=installer
OutputBaseFilename=FileButler-Setup-{#MyAppVersion}
PrivilegesRequired=lowest

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "启动 FileButler"; Flags: nowait postinstall; Check: ShouldLaunchAfterInstall

[UninstallRun]
; 卸载前强制结束主进程与 AI Worker，并尝试卸载可选的 NTFS 极速索引服务，避免文件被占用
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM FileButler.exe"; Flags: runhidden; RunOnceId: "KillApp"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM fb-ai-worker.exe"; Flags: runhidden; RunOnceId: "KillWorker"
Filename: "{app}\FileButlerUsnSvc.exe"; Parameters: "--uninstall"; Flags: runhidden skipifdoesntexist; RunOnceId: "UninstallUsnSvc"

[Code]
var
  DataDirPage: TInputDirWizardPage;
  IndexModePage: TInputOptionWizardPage;
  HadPointer: Boolean;
  HasExistingDb: Boolean;

function PointerFile: String;
begin
  Result := ExpandConstant('{userappdata}\FileButler\datadir.txt');
end;

function DefaultDataDir: String;
begin
  Result := ExpandConstant('{userappdata}\FileButler');
end;

// 读取指针里「生效中」的数据目录；返回 '' 表示没有或读不出来。
// 指针由应用按 UTF-8 写入，Inno 按 ANSI 解码，含中文的路径可能读成乱码；
// 用目录存在性兜底：读出来不是有效目录就当没读到，页面退回默认值。
// （纯 ASCII 路径如 F:\filebutler 不受影响，这正是绝大多数场景）
function ExistingDataDir: String;
var
  Raw: AnsiString;
  S: String;
begin
  Result := '';
  if not HadPointer then Exit;
  if LoadStringFromFile(PointerFile, Raw) then begin
    S := Trim(string(Raw));
    if (S <> '') and DirExists(S) then
      Result := S;
  end;
end;

// 去掉末尾反斜杠再比较，否则 "D:\FB" 和 "D:\FB\" 会被当成两个不同位置
function StripTrailing(const S: String): String;
begin
  Result := S;
  while (Length(Result) > 3) and (Copy(Result, Length(Result), 1) = '\') do
    Result := Copy(Result, 1, Length(Result) - 1);
end;

procedure InitializeWizard;
var
  Existing: String;
begin
  HadPointer := FileExists(PointerFile);
  DataDirPage := CreateInputDirPage(wpSelectDir,
    '数据存储位置', '索引数据库与缩略图缓存存放在哪里？',
    'FileButler 会把索引数据库（可能长到几百 MB 到几 GB）和缩略图缓存放在下面这个目录。'
    + #13#10 + '默认在 C 盘的用户目录。如果 C 盘空间紧张，可以换到其他盘。'
    + #13#10 + '装完之后也能在应用内「设置 → 数据存储位置」随时迁移，改错了不会丢数据。',
    False, DefaultDataDir);
  DataDirPage.Add('数据目录：');
  if HadPointer then begin
    // 更新安装：预填当前生效的数据目录，而不是每次都默认 C 盘——
    // 用户不会一直挪数据库位置，升级时应当原样保持，除非他主动改。
    // 页面只做展示与可选修改，真正写不写指针仍由 EffectiveDataDir 判断
    DataDirPage.Description :=
      '检测到已有数据目录（下面已填好）。直接「下一步」保持不变，'
      + #13#10 + '数据库和缩略图不会被移动或改动。'
      + #13#10 + '只有把目录改成别的位置，安装器才会切换数据目录。';
    Existing := ExistingDataDir;
    if Existing <> '' then
      DataDirPage.Values[0] := Existing
    else
      DataDirPage.Values[0] := DefaultDataDir;
  end else
    DataDirPage.Values[0] := DefaultDataDir;

  // 判断当前生效数据目录是否已有数据库（用于保护老用户升级不被覆盖偏好）
  Existing := ExistingDataDir;
  if Existing = '' then Existing := DefaultDataDir;
  HasExistingDb := FileExists(Existing + '\catalog.db') or FileExists(Existing + '\filebutler.db');

  IndexModePage := CreateInputOptionPage(DataDirPage.ID,
    '创建索引库', '选择首次启动的索引方式',
    '勾选详细索引可搜正文、AI 问答和找图；取消则仅用轻量的 NTFS 快速索引（随时可在设置更改）。',
    False, False);
  IndexModePage.Add('创建详细索引库（推荐，支持全文与语义搜索）');
  IndexModePage.Add('安装 NTFS 极速索引服务（需管理员授权）');
  if HasExistingDb then begin
    IndexModePage.Description :=
      '检测到已有索引库，默认保持当前配置不变。';
    IndexModePage.Values[0] := False;
    IndexModePage.Values[1] := False;
  end else begin
    IndexModePage.Values[0] := True;
    IndexModePage.Values[1] := True;
  end;
end;

// 本次安装最终要写入的目录；返回 '' 表示不动指针。
// 原则：页面/参数的值与「现状」相同 = 不动指针，只有主动给了新位置才写。
// 无人值守安装不能拿页面上的值当"用户的选择"：真正无人值守时根本没人做过这个选择；
// 而"以为自己是静默、其实不是"的情况更危险——/VERYSILENT 会被 Git Bash 改写成本地路径，
// 向导于是照样弹出来，页面上留的是坐在屏幕前那个人填的值，跟调用方的意图无关。
// 静默模式只认显式的 /DATADIR= 参数（显式传参 = 明确要迁移，已有指针也生效）。
function EffectiveDataDir: String;
var
  Param, Chosen, Effective: String;
begin
  Result := '';
  Param := ExpandConstant('{param:datadir|}');
  if WizardSilent then
  begin
    if Param <> '' then Result := Param;
    Exit;
  end;
  Chosen := DataDirPage.Values[0];
  if Param <> '' then Chosen := Param;
  // 与「生效中」的目录相同 → 不动指针；无指针时选了默认目录同理，也不用写
  Effective := ExistingDataDir;
  if Effective = '' then
    Effective := DefaultDataDir;
  if CompareText(StripTrailing(Chosen), StripTrailing(Effective)) = 0 then Exit;
  Result := Chosen;
end;

// 交互式安装按用户勾选启动；静默安装默认不弹窗，
// 仅在应用内自动更新显式传入 /LAUNCHAFTER=1 时拉起新版窗口。
function ShouldLaunchAfterInstall: Boolean;
begin
  if not WizardSilent then
    Result := True
  else
    Result := ExpandConstant('{param:launchafter|0}') = '1';
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ResultCode: Integer;
  Cmd, Target, Preset, UsnExe: String;
begin
  if CurStep <> ssPostInstall then Exit;
  Target := EffectiveDataDir;
  if Target = '' then begin
    if HadPointer then
      Log('检测到已有 datadir.txt，页面预填了当前数据目录；与现状相同则指针不动')
    else if WizardSilent then
      Log('无人值守安装且未指定 /DATADIR，数据目录沿用默认位置')
    else
      Log('数据目录沿用默认位置，无需写指针');
  end else begin
    Log('数据目录将设为: ' + Target);
    // 让应用自己写指针（FileButler.exe --set-data-dir），确保 UTF-8 编码不乱码
    Cmd := '--set-data-dir "' + Target + '"';
    if Exec(ExpandConstant('{app}\FileButler.exe'), Cmd, '', SW_HIDE,
            ewWaitUntilTerminated, ResultCode) then begin
      if ResultCode <> 0 then begin
        Log('设置数据目录失败，返回码 ' + IntToStr(ResultCode));
        MsgBox('已安装到 ' + ExpandConstant('{app}') + #13#10
          + '但数据目录 ' + Target + ' 用不了（无法创建或不可写），'
          + '应用将使用默认位置。' + #13#10
          + '你可以在「设置 → 存储与备份」里重新指定。',
          mbInformation, MB_OK);
      end;
    end else begin
      Log('无法启动 FileButler.exe 设置数据目录');
      MsgBox('已安装到 ' + ExpandConstant('{app}') + #13#10
        + '但设置数据目录失败，应用将使用默认位置。' + #13#10
        + '你可以在「设置 → 存储与备份」里重新指定。',
        mbInformation, MB_OK);
    end;
  end;

  // 写入安装向导选择的索引模式（全新安装必写；老用户仅在主动勾选时写入）
  if (not WizardSilent) and ((not HasExistingDb) or IndexModePage.Values[0]) then begin
    if IndexModePage.Values[0] then
      Preset := 'detailed'
    else
      Preset := 'fast';
    Log('写入安装索引预设: ' + Preset);
    Exec(ExpandConstant('{app}\FileButler.exe'), '--set-install-preset ' + Preset,
         '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end;

  // 若勾选了 NTFS 极速索引服务，触发一次管理员授权安装（用户取消也不阻断主程序安装）
  if (not WizardSilent) and IndexModePage.Values[1] then begin
    UsnExe := ExpandConstant('{app}\FileButlerUsnSvc.exe');
    if FileExists(UsnExe) then begin
      Log('安装 NTFS 极速索引服务: ' + UsnExe);
      ShellExec('runas', UsnExe, '--install', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    end;
  end;
end;
