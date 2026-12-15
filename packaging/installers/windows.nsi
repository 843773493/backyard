Unicode true

!ifndef VERSION
  !error "VERSION is required"
!endif
!ifndef INPUTDIR
  !error "INPUTDIR is required"
!endif
!ifndef OUTPUT
  !error "OUTPUT is required"
!endif

!define MUI_ICON "${INPUTDIR}\runtime\application\resources\branding\icon.ico"
!define MUI_UNICON "${INPUTDIR}\runtime\application\resources\branding\icon.ico"
!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "WordFunc.nsh"
!ifdef ONLINE_UPDATE
  !include "FileFunc.nsh"
  SilentInstall silent
!endif
!include "${COMPONENT_PAYLOAD}"

Name "BoxTeam"
OutFile "${OUTPUT}"
InstallDir "$PROGRAMFILES64\BoxTeam"
InstallDirRegKey HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\BoxTeam" "InstallLocation"
RequestExecutionLevel admin
ShowInstDetails show
ShowUninstDetails show

Var PreviousInstall
Var PreviousVersion
Var Incoming
Var Backup
Var Replacing
Var RemovalFailed
Var RmSession
Var LifecycleNode
Var LifecycleScript
Var RetainedRoot
Var LaunchPath
Var LaunchArguments
Var ShortcutsChanged
!ifdef ONLINE_UPDATE
Var UpdateRoot
Var UpdateId
Var UpdateHome
Var UpdateAccepted
Var UpdateDataMigration
Var TrialStarted
Var RollingBack
Var UpdateFailure
!endif

; 只替换这些程序资产；Home、工作区和安装目录中的其它文件均不参与。
!macro ProgramEntries ACTION
  !insertmacro ${ACTION} "launcher" "directory"
  !insertmacro ${ACTION} "runtime" "directory"
  !insertmacro ${ACTION} "BoxTeam.exe" "file"
  !insertmacro ${ACTION} "BoxTeamDoctor.exe" "file"
  !insertmacro ${ACTION} "boxteam.cmd" "file"
  !insertmacro ${ACTION} "boxteam-doctor.cmd" "file"
  !insertmacro ${ACTION} "README.txt" "file"
  !insertmacro ${ACTION} "Uninstall.exe" "file"
!macroend

!macro LogFunction PREFIX
Function ${PREFIX}LogMessage
  Exch $0
  Push $1
  DetailPrint "$0"
  FileOpen $1 "$TEMP\BoxTeam-install.log" a
  FileSeek $1 0 END
  FileWriteUTF16LE $1 "$0$\r$\n"
  FileClose $1
  Pop $1
  Pop $0
FunctionEnd
!macroend
!insertmacro LogFunction ""
!insertmacro LogFunction "un."

!macro Fail PREFIX MESSAGE
  Push "${MESSAGE}"
  Call ${PREFIX}LogMessage
  !if "${PREFIX}" == ""
    !ifdef ONLINE_UPDATE
      ${If} $UpdateAccepted == 1
      ${AndIf} $RollingBack != 1
        StrCpy $UpdateFailure "${MESSAGE}"
      ${Else}
        MessageBox MB_ICONSTOP|MB_OK "${MESSAGE}$\r$\n安装日志：$TEMP\BoxTeam-install.log"
      ${EndIf}
    !else
      MessageBox MB_ICONSTOP|MB_OK "${MESSAGE}$\r$\n安装日志：$TEMP\BoxTeam-install.log" /SD IDOK
    !endif
  !else
    MessageBox MB_ICONSTOP|MB_OK "${MESSAGE}$\r$\n安装日志：$TEMP\BoxTeam-install.log" /SD IDOK
  !endif
  Abort
!macroend

!macro SelectComponent KEY DIGEST
  ; 同版修复重新解包，即使组件清单仍然匹配。
  ${If} $PreviousInstall != ""
  ${AndIf} $PreviousVersion != "${VERSION}"
    ReadINIStr $0 "$INSTDIR\runtime\.boxteam-components.ini" "sha256-v1" "${KEY}"
    ${If} $0 == "${DIGEST}"
      ClearErrors
      CreateDirectory "$PLUGINSDIR\retain\${KEY}"
      IfErrors 0 payload_done_${KEY}
      !insertmacro Fail "" "无法记录待复用组件：${KEY}"
    ${EndIf}
  ${EndIf}
!macroend

!ifndef ONLINE_UPDATE
Function PreviewInstalledUpgrade
  nsExec::ExecToStack /TIMEOUT=130000 '"$LifecycleNode" "$LifecycleScript" "$INSTDIR" --preview-upgrade "$TEMP\BoxTeam-install.log"'
  Pop $4
  Pop $1
  ${If} $4 != 0
    ${If} $1 != ""
      Push "$1"
      Call LogMessage
    ${EndIf}
    !insertmacro Fail "" "配置和数据升级预检未通过（$4）。请查看安装日志中的来源和处理提示。原程序尚未替换。"
  ${EndIf}
FunctionEnd
!endif

Function .onInit
  Push "开始安装 ${VERSION}：$INSTDIR"
  Call LogMessage
  Call AcquireInstallationMutex
  SetRegView 64
  ReadRegStr $PreviousInstall HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\BoxTeam" "InstallLocation"
  ReadRegStr $PreviousVersion HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\BoxTeam" "DisplayVersion"
  ${If} $PreviousInstall != ""
    StrCpy $INSTDIR $PreviousInstall
    ${VersionCompare} $PreviousVersion "${VERSION}" $0
    ${If} $0 == 1
      Push "拒绝降级：已安装 $PreviousVersion，请求 ${VERSION}"
      Call LogMessage
      MessageBox MB_ICONSTOP|MB_OK "已安装 $PreviousVersion，不能用 ${VERSION} 覆盖较新版本。" /SD IDOK
      SetErrorLevel 1638
      Quit
    ${EndIf}
  ${EndIf}
  !ifdef ONLINE_UPDATE
    ; 提升引导程序只保留系统路径，工作进程的就绪核对也需要系统 PowerShell。
    System::Call 'kernel32::SetEnvironmentVariableW(w "PATH", w "$WINDIR\System32;$WINDIR\System32\WindowsPowerShell\v1.0")'
    ${GetParameters} $0
    ${GetOptions} $0 "/BOXTEAM_UPDATE=" $UpdateId
    StrCpy $0 $UpdateId
    ; RPC 将 UUID 写入调用者提供的 16 字节缓冲区。
    System::Alloc 16
    Pop $1
    System::Call 'rpcrt4::UuidFromStringW(w r0, p r1) i .r2'
    System::Free $1
    ${If} $2 != 0
    ${OrIf} $PreviousInstall == ""
      !insertmacro Fail "" "增量执行器必须由已安装的 BoxTeam 受保护入口启动。"
    ${EndIf}
    StrCpy $UpdateRoot "$INSTDIR\.boxteam-updates\$UpdateId"
    ReadINIStr $0 "$UpdateRoot\transaction.ini" "transaction" "id"
    ReadINIStr $1 "$UpdateRoot\transaction.ini" "transaction" "to"
    ReadINIStr $2 "$UpdateRoot\transaction.ini" "transaction" "from"
    ReadINIStr $3 "$INSTDIR\runtime\.boxteam-components.ini" "installation" "generation"
    ${If} $0 != $UpdateId
    ${OrIf} $1 != "${VERSION}"
    ${OrIf} $2 != $3
    ${OrIf} $2 == ""
      !insertmacro Fail "" "安装代次变化或增量暂存不存在，原程序未修改。"
    ${EndIf}
    ReadINIStr $UpdateHome "$UpdateRoot\transaction.ini" "transaction" "home"
    System::Call 'kernel32::SetEnvironmentVariableW(w "BOXTEAM_HOME", w "$UpdateHome")'
    ReadINIStr $0 "$UpdateRoot\transaction.ini" "transaction" "installer_pid"
    System::Call 'kernel32::OpenProcess(i 0x00100000, i 0, i r0) p .r1'
    ${If} $1 != 0
      System::Call 'kernel32::WaitForSingleObject(p r1, i 10000) i .r2'
      System::Call 'kernel32::CloseHandle(p r1)'
      ${If} $2 != 0
        !insertmacro Fail "" "安装准备进程未释放原程序，原程序未修改。"
      ${EndIf}
    ${EndIf}
  !endif
FunctionEnd

!ifdef ONLINE_UPDATE
!macro UpdateWorker PHASE
  nsExec::ExecToStack /TIMEOUT=300000 '"$UpdateRoot\node.exe" "$PLUGINSDIR\update-worker.mjs" --worker ${PHASE} "$INSTDIR" "$UpdateRoot"'
  Pop $0
  Pop $1
  Push "$1"
  Call LogMessage
!macroend
!macro StopOwnedLauncher
  nsExec::ExecToStack /TIMEOUT=180000 '"$UpdateRoot\node.exe" "$PLUGINSDIR\windows-lifecycle.mjs" "$INSTDIR"'
  Pop $0
  Pop $1
  Push "$1"
  Call LogMessage
!macroend

Function CloseUpdateDesktop
  ; 向原 Electron 实例请求正常退出，并等待其保存工作台状态和释放程序文件。
  nsExec::ExecToStack /TIMEOUT=15000 '"$INSTDIR\runtime\desktop\boxteam.exe" --installed-tray --update-quit=$UpdateId'
  Pop $0
  Pop $1
  Push "$1"
  Call LogMessage
  ${If} $0 != 0
    !insertmacro Fail "" "无法向桌面发送更新退出请求（$0），详见安装日志。"
  ${EndIf}
  Call WaitForUpdateDesktopRelease
FunctionEnd
!endif

Function ValidateInstallationDirectory
  ${If} $PreviousInstall != ""
    GetFullPathName $0 $INSTDIR
    GetFullPathName $1 $PreviousInstall
    ${If} $0 != $1
      MessageBox MB_ICONSTOP|MB_OK "升级请使用原安装目录：$PreviousInstall" /SD IDOK
      Abort
    ${EndIf}
  ${EndIf}
FunctionEnd

!macro RejectUnregisteredEntry ENTRY KIND
  ${If} ${FileExists} "$INSTDIR\${ENTRY}"
    !insertmacro Fail "" "目录中已有未登记的程序资产：$INSTDIR\${ENTRY}。请选择空目录，原文件未修改。"
  ${EndIf}
!macroend

; 同一份清理实现用于安装回滚和卸载，只处理传入的程序资产目录。
!macro RemovalFunction PREFIX
Function ${PREFIX}RemoveProgramTree
  Exch $0
  Push $1
  Push $2
  FindFirst $1 $2 "$0\*"
  loop:
    StrCmp $2 "" done
    StrCmp $2 "." next
    StrCmp $2 ".." next
    ClearErrors
    IfFileExists "$0\$2\*" 0 file
      Push "$0\$2"
      Call ${PREFIX}RemoveProgramTree
      RMDir "$0\$2"
      Goto checked
    file:
      SetFileAttributes "$0\$2" NORMAL
      Delete "$0\$2"
    checked:
      ${If} ${Errors}
        DetailPrint "无法删除程序资产：$0\$2"
        StrCpy $RemovalFailed 1
      ${EndIf}
    next:
      FindNext $1 $2
      Goto loop
  done:
  FindClose $1
  ClearErrors
  Pop $2
  Pop $1
  Pop $0
FunctionEnd
!macroend
!insertmacro RemovalFunction ""
!insertmacro RemovalFunction "un."

!include "${__FILEDIR__}\windows-processes.nsh"

!macro BackupEntry ENTRY KIND
  IfFileExists "$INSTDIR\${ENTRY}" 0 backup_done_${ENTRY}
  ClearErrors
  Rename "$INSTDIR\${ENTRY}" "$Backup\${ENTRY}"
  IfErrors 0 backup_done_${ENTRY}
    !insertmacro Fail "" "无法备份 ${ENTRY}，停止替换。"
  backup_done_${ENTRY}:
!macroend

!macro InstallEntry ENTRY KIND
  IfFileExists "$Incoming\${ENTRY}" 0 install_done_${ENTRY}
  ClearErrors
  Rename "$Incoming\${ENTRY}" "$INSTDIR\${ENTRY}"
  IfErrors 0 install_done_${ENTRY}
    !insertmacro Fail "" "无法安装 ${ENTRY}，恢复原程序。"
  install_done_${ENTRY}:
!macroend

!macro MoveRetained GROUP KEY ENTRY PARENT
  IfFileExists "$PLUGINSDIR\retain\${GROUP}" 0 move_done_${KEY}
  ClearErrors
  CreateDirectory "$Incoming\${PARENT}"
  Rename "$Backup\${ENTRY}" "$Incoming\${ENTRY}"
  IfErrors 0 move_done_${KEY}
  !insertmacro Fail "" "无法复用已安装组件：${ENTRY}"
  move_done_${KEY}:
!macroend

!macro RestoreRetained GROUP KEY ENTRY PARENT
  IfFileExists "$PLUGINSDIR\retain\${GROUP}" 0 restore_retained_done_${KEY}
  ; 已在旧目录的组件无需恢复，包含更换尚未进行到该组件的情况。
  IfFileExists "$Backup\${ENTRY}" restore_retained_done_${KEY}
  ClearErrors
  Rename "$RetainedRoot\${ENTRY}" "$Backup\${ENTRY}"
  IfErrors 0 restore_retained_done_${KEY}
  StrCpy $RemovalFailed 1
  DetailPrint "无法归还原组件：$RetainedRoot\${ENTRY}"
  restore_retained_done_${KEY}:
!macroend

!macro RemoveEntry ROOT ENTRY KIND PREFIX
  IfFileExists "${ROOT}\${ENTRY}" 0 remove_done_${ENTRY}
  ClearErrors
  !if "${KIND}" == "directory"
    Push "${ROOT}\${ENTRY}"
    Call ${PREFIX}RemoveProgramTree
    RMDir "${ROOT}\${ENTRY}"
  !else
    SetFileAttributes "${ROOT}\${ENTRY}" NORMAL
    Delete "${ROOT}\${ENTRY}"
  !endif
  ${If} ${Errors}
    StrCpy $RemovalFailed 1
    DetailPrint "无法删除：${ROOT}\${ENTRY}"
  ${EndIf}
  remove_done_${ENTRY}:
!macroend

!macro RestoreEntry ENTRY KIND
  ; 没有旧副本时，只有整轮备份已完成才允许移除本轮新建资产。
  IfFileExists "$Backup\${ENTRY}" restore_${ENTRY}
  ${If} $Replacing != 2
    Goto restore_done_${ENTRY}
  ${EndIf}
  restore_${ENTRY}:
  !insertmacro RemoveEntry "$INSTDIR" "${ENTRY}" "${KIND}" ""
  IfFileExists "$Backup\${ENTRY}" 0 restore_done_${ENTRY}
  ClearErrors
  Rename "$Backup\${ENTRY}" "$INSTDIR\${ENTRY}"
  ${If} ${Errors}
    StrCpy $RemovalFailed 1
    DetailPrint "旧副本保留在：$Backup\${ENTRY}"
  ${EndIf}
  restore_done_${ENTRY}:
!macroend

!macro SaveLaunchShortcut DIRECTORY BACKUP
  ${If} ${FileExists} "${DIRECTORY}\BoxTeam.lnk"
    CreateDirectory "$PLUGINSDIR\${BACKUP}"
    CopyFiles /SILENT "${DIRECTORY}\BoxTeam.lnk" "$PLUGINSDIR\${BACKUP}"
  ${EndIf}
!macroend

!macro RestoreLaunchShortcut DIRECTORY BACKUP
  ${If} ${FileExists} "$PLUGINSDIR\${BACKUP}\BoxTeam.lnk"
    CopyFiles /SILENT "$PLUGINSDIR\${BACKUP}\BoxTeam.lnk" "${DIRECTORY}"
  ${Else}
    Delete "${DIRECTORY}\BoxTeam.lnk"
  ${EndIf}
!macroend

Function RollbackInstallation
  !ifdef ONLINE_UPDATE
    ${If} $RollingBack == 1
      Return
    ${EndIf}
    StrCpy $RollingBack 1
    ${If} $TrialStarted == 1
      Call CloseUpdateDesktop
      !insertmacro StopOwnedLauncher
      ${If} $0 != 0
        Push "试启动进程仍在使用新版，保留原程序与安装事务 $UpdateRoot。"
        Call LogMessage
        Return
      ${EndIf}
      Call RequireProgramFilesReleased
      ${If} $UpdateDataMigration == "migration"
        StrCpy $UpdateFailure "$UpdateFailure$\r$\n数据可能已迁移。已保留两版程序、数据原件及事务，请按安装日志处理：$UpdateRoot"
        Push "$UpdateFailure"
        Call LogMessage
        Return
      ${EndIf}
    ${EndIf}
  !endif
  ${If} $Replacing != ""
    StrCpy $RemovalFailed 0
    ${If} $Replacing == 2
      StrCpy $RetainedRoot $Incoming
      IfFileExists "$Incoming\runtime" +2
        StrCpy $RetainedRoot $INSTDIR
      !insertmacro RetainedComponents RestoreRetained
      ${If} $RemovalFailed == 1
        MessageBox MB_ICONSTOP|MB_OK "复用组件未完全归还。旧程序和暂存目录保留在 $INSTDIR，请勿删除。" /SD IDOK
        Return
      ${EndIf}
    ${EndIf}
    !insertmacro ProgramEntries RestoreEntry
    RMDir "$Backup"
    ${If} $RemovalFailed == 1
      MessageBox MB_ICONSTOP|MB_OK "恢复未完全成功。旧程序副本保留在 $Backup，请勿删除。" /SD IDOK
      Return
    ${EndIf}
    StrCpy $Replacing ""
    ${If} $PreviousInstall != ""
      ${If} $ShortcutsChanged == 1
        ClearErrors
        !insertmacro RestoreLaunchShortcut "$SMPROGRAMS\BoxTeam" "start-menu"
        !insertmacro RestoreLaunchShortcut "$DESKTOP" "desktop"
        ${If} ${Errors}
          MessageBox MB_ICONSTOP|MB_OK "未能完整恢复旧版快捷方式。请从安装目录启动原程序。" /SD IDOK
        ${EndIf}
      ${EndIf}
      WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\BoxTeam" "DisplayVersion" "$PreviousVersion"
      WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\BoxTeam" "InstallLocation" "$PreviousInstall"
    ${Else}
      DeleteRegKey HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\BoxTeam"
      Delete "$DESKTOP\BoxTeam.lnk"
      Delete "$SMPROGRAMS\BoxTeam\BoxTeam.lnk"
      Delete "$SMPROGRAMS\BoxTeam\BoxTeam Doctor.lnk"
      RMDir "$SMPROGRAMS\BoxTeam"
    ${EndIf}
  ${EndIf}
  ${If} $Incoming != ""
    RMDir /r "$Incoming"
  ${EndIf}
  !ifdef ONLINE_UPDATE
    ${If} $UpdateAccepted == 1
      !insertmacro UpdateWorker "finish"
      ${If} $0 == 0
        StrCpy $LaunchPath "$INSTDIR\runtime\desktop\boxteam.exe"
        StrCpy $LaunchArguments "--installed-tray --show-client"
        Call StartApplication
      ${EndIf}
    ${EndIf}
  !endif
FunctionEnd

Function .onInstFailed
  Call RollbackInstallation
  !ifdef ONLINE_UPDATE
    ${If} $UpdateFailure != ""
      MessageBox MB_ICONSTOP|MB_OK "$UpdateFailure$\r$\n安装日志：$TEMP\BoxTeam-install.log"
    ${EndIf}
  !endif
FunctionEnd

Function StartApplication
  ; 由原生启动器委托桌面 Shell 启动，避免把安装器的管理员权限传给应用。
  System::Call 'kernel32::SetEnvironmentVariableW(w "BOXTEAM_NO_PAUSE", w "1")'
  nsExec::ExecToLog '"$INSTDIR\BoxTeam.exe" --installer-launch "$LaunchPath" "$LaunchArguments"'
  Pop $0
  ${If} $0 != 0
    MessageBox MB_ICONSTOP|MB_OK "程序已安装，但启动失败（$0）。请从桌面快捷方式重试。" /SD IDOK
    SetErrorLevel 1
  ${EndIf}
FunctionEnd

VIProductVersion "${VERSION}.0"
VIAddVersionKey "ProductName" "BoxTeam"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "FileDescription" "BoxTeam Windows Installer"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "LegalCopyright" "BoxTeam"

!define MUI_ABORTWARNING
!define MUI_CUSTOMFUNCTION_ABORT RollbackInstallation
!insertmacro MUI_PAGE_WELCOME
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE ValidateInstallationDirectory
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_FUNCTION StartApplication
!define MUI_FINISHPAGE_RUN_TEXT "启动 BoxTeam"
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_LANGUAGE "SimpChinese"

Section "BoxTeam" MainSection
  SetShellVarContext all
  Call ValidateInstallationDirectory
  ${If} $PreviousInstall == ""
    !insertmacro ProgramEntries RejectUnregisteredEntry
  ${EndIf}
  ${If} ${FileExists} "$INSTDIR\.boxteam-previous\*"
    !insertmacro Fail "" "检测到上次安装的旧程序副本，请先处理 $INSTDIR\.boxteam-previous。"
  ${EndIf}
  ${If} ${FileExists} "$INSTDIR\.boxteam-incoming\*"
    !insertmacro Fail "" "检测到上次安装的待安装目录，请先处理 $INSTDIR\.boxteam-incoming。"
  ${EndIf}
  !ifndef ONLINE_UPDATE
    ${If} $PreviousInstall != ""
      MessageBox MB_ICONQUESTION|MB_OKCANCEL|MB_DEFBUTTON2 "升级会关闭正在运行的 BoxTeam 客户端和后台服务。是否继续？" /SD IDOK IDOK confirmed
      SetErrorLevel 1602
      Abort
      confirmed:
    ${EndIf}
  !endif
  StrCpy $Incoming "$INSTDIR\.boxteam-incoming"
  StrCpy $Backup "$INSTDIR\.boxteam-previous"
  InitPluginsDir
  !ifdef ONLINE_UPDATE
    ClearErrors
    Rename "$UpdateRoot\payload" "$Incoming"
    ${If} ${Errors}
      !insertmacro Fail "" "受保护的更新暂存无法进入安装事务。"
    ${EndIf}
  !endif
  !insertmacro ExtractPayload
  System::Call 'ole32::CoCreateGuid(g .r0) i .r1'
  ${If} $1 != 0
    !insertmacro Fail "" "无法生成安装代次，原程序未修改。"
  ${EndIf}
  ClearErrors
  WriteINIStr "$Incoming\runtime\.boxteam-components.ini" "installation" "generation" "$0"
  ${If} ${Errors}
    !insertmacro Fail "" "无法登记安装代次，原程序未修改。"
  ${EndIf}
  SetOutPath "$PLUGINSDIR"
  File /oname=windows-lifecycle.mjs "${__FILEDIR__}\windows-lifecycle.mjs"
  System::Call 'kernel32::SetEnvironmentVariableW(w "BOXTEAM_NO_PAUSE", w "1")'
  !ifdef ONLINE_UPDATE
    File /oname=update-worker.mjs "${INPUTDIR}\launcher\windows-apply-update.mjs"
    !insertmacro UpdateWorker "accept"
    ${If} $0 != 0
      !insertmacro Fail "" "在线更新预检未通过，原程序继续运行。详见安装日志。"
    ${EndIf}
    StrCpy $UpdateAccepted 1
  !endif
  ${If} $PreviousInstall != ""
    StrCpy $LifecycleNode "$Incoming\runtime\node\node.exe"
    IfFileExists "$LifecycleNode" +2
      StrCpy $LifecycleNode "$INSTDIR\runtime\node\node.exe"
    StrCpy $LifecycleScript "$PLUGINSDIR\windows-lifecycle.mjs"
    !ifdef ONLINE_UPDATE
      Call CloseUpdateDesktop
      Call RequestLauncherStop
      ${If} $0 != 0
        !insertmacro Fail "" "后台未确认停止（$0），原程序未替换。详见安装日志。"
      ${EndIf}
      Call RequireProgramFilesReleased
      !insertmacro UpdateWorker "before-trial"
      ${If} $0 != 0
        !insertmacro Fail "" "停旧后数据预检失败，原程序未替换。详见安装日志。"
      ${EndIf}
      ${If} $1 != "compatible"
      ${AndIf} $1 != "migration"
        !insertmacro Fail "" "停旧后数据预检结果无效，原程序未替换。详见安装日志。"
      ${EndIf}
      StrCpy $UpdateDataMigration "$1"
    !else
      Call PreviewInstalledUpgrade
      Call CloseInstalledApplications
      Call PreviewInstalledUpgrade
    !endif
  ${EndIf}
  ClearErrors
  CreateDirectory "$Backup"
  ${If} ${Errors}
    !insertmacro Fail "" "无法创建旧程序备份目录，原程序未替换。"
  ${EndIf}
  StrCpy $Replacing 1
  !insertmacro ProgramEntries BackupEntry
  StrCpy $Replacing 2
  !insertmacro RetainedComponents MoveRetained
  !insertmacro ProgramEntries InstallEntry
  ClearErrors
  CopyFiles /SILENT "$PLUGINSDIR\windows-lifecycle.mjs" "$INSTDIR\launcher\windows-lifecycle.mjs"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  ${If} ${Errors}
    !insertmacro Fail "" "安装维护入口写入失败，恢复原程序。"
  ${EndIf}
  SetOutPath "$INSTDIR"

  StrCpy $LaunchPath "$INSTDIR\BoxTeam.exe"
  StrCpy $LaunchArguments ""
  ${If} ${FileExists} "$INSTDIR\runtime\desktop\boxteam.exe"
    StrCpy $LaunchPath "$INSTDIR\runtime\desktop\boxteam.exe"
    StrCpy $LaunchArguments "--installed-tray --show-client"
  ${EndIf}
  !ifdef ONLINE_UPDATE
    StrCpy $TrialStarted 1
    StrCpy $LaunchArguments "--installed-tray --show-client --update-trial=$UpdateId"
    Call StartApplication
    !insertmacro UpdateWorker "ready"
    ${If} $0 != 0
      !insertmacro Fail "" "新版工作台未就绪。详见安装日志。"
    ${EndIf}
    StrCpy $LaunchArguments "--installed-tray --show-client"
  !endif
  ClearErrors
  ${If} $PreviousInstall != ""
    !insertmacro SaveLaunchShortcut "$SMPROGRAMS\BoxTeam" "start-menu"
    !insertmacro SaveLaunchShortcut "$DESKTOP" "desktop"
    ${If} ${Errors}
      !insertmacro Fail "" "无法备份快捷方式，恢复原程序。"
    ${EndIf}
    StrCpy $ShortcutsChanged 1
  ${EndIf}
  CreateDirectory "$SMPROGRAMS\BoxTeam"
  CreateShortCut "$SMPROGRAMS\BoxTeam\BoxTeam.lnk" "$LaunchPath" "$LaunchArguments" "$LaunchPath" 0
  CreateShortCut "$SMPROGRAMS\BoxTeam\BoxTeam Doctor.lnk" "$INSTDIR\BoxTeamDoctor.exe" "--json" "$INSTDIR\BoxTeamDoctor.exe" 0
  CreateShortCut "$DESKTOP\BoxTeam.lnk" "$LaunchPath" "$LaunchArguments" "$LaunchPath" 0
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\BoxTeam" "DisplayName" "BoxTeam"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\BoxTeam" "DisplayIcon" '"$INSTDIR\BoxTeam.exe",0'
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\BoxTeam" "DisplayVersion" "${VERSION}"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\BoxTeam" "InstallLocation" "$INSTDIR"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\BoxTeam" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegDWORD HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\BoxTeam" "NoModify" 1
  WriteRegDWORD HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\BoxTeam" "NoRepair" 1
  ${If} ${Errors}
    !insertmacro Fail "" "快捷方式或安装记录写入失败，恢复原程序。"
  ${EndIf}
  !ifdef ONLINE_UPDATE
    !insertmacro UpdateWorker "finish"
    ${If} $0 != 0
      !insertmacro Fail "" "新版安装未能确认，将恢复原程序。"
    ${EndIf}
    Push "在线安装就绪并已提交：${VERSION} ($UpdateId)"
    Call LogMessage
  !endif
  StrCpy $Replacing ""
  Push "$Backup"
  StrCpy $RemovalFailed 0
  Call RemoveProgramTree
  RMDir "$Backup"
  RMDir /r "$Incoming"
  ${If} $RemovalFailed == 1
    !ifdef ONLINE_UPDATE
      MessageBox MB_ICONEXCLAMATION|MB_OK "已更新到 BoxTeam ${VERSION}，旧程序清理未完成：$Backup。"
    !else
      MessageBox MB_ICONEXCLAMATION|MB_OK "新版已安装，旧程序清理未完成：$Backup。用户数据未删除。" /SD IDOK
    !endif
  !ifdef ONLINE_UPDATE
  ${Else}
    MessageBox MB_ICONINFORMATION|MB_OK "已更新到 BoxTeam ${VERSION}。"
  !endif
  ${EndIf}
SectionEnd

Function un.onInit
  Call un.AcquireInstallationMutex
  SetRegView 64
  SetShellVarContext all
FunctionEnd

!macro UninstallEntry ENTRY KIND
  !insertmacro RemoveEntry "$INSTDIR" "${ENTRY}" "${KIND}" "un."
!macroend

Section "Uninstall"
  StrCpy $LifecycleNode "$INSTDIR\runtime\node\node.exe"
  StrCpy $LifecycleScript "$INSTDIR\launcher\windows-lifecycle.mjs"
  Call un.CloseInstalledApplications
  StrCpy $RemovalFailed 0
  !insertmacro ProgramEntries UninstallEntry
  ${If} $RemovalFailed == 1
    !insertmacro Fail "un." "部分程序文件仍被占用；用户数据与安装记录已保留，请关闭程序后重试。"
  ${EndIf}
  Delete "$DESKTOP\BoxTeam.lnk"
  Delete "$SMPROGRAMS\BoxTeam\BoxTeam.lnk"
  Delete "$SMPROGRAMS\BoxTeam\BoxTeam Doctor.lnk"
  RMDir "$SMPROGRAMS\BoxTeam"
  DeleteRegKey HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\BoxTeam"
  RMDir "$INSTDIR"
SectionEnd
