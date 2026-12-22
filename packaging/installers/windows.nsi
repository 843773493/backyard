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
!ifndef PRODUCT_NAME
  !define PRODUCT_NAME "Backyard"
!endif
!ifndef PRODUCT_HOME
  !define PRODUCT_HOME ".backyard"
!endif
!define DEFAULT_INSTALL_DIRECTORY "$LOCALAPPDATA\Programs\${PRODUCT_NAME}"
!define DEFAULT_HOME_DIRECTORY "$PROFILE\${PRODUCT_HOME}"

!define MUI_ICON "${INPUTDIR}\runtime\application\resources\branding\icon.ico"
!define MUI_UNICON "${INPUTDIR}\runtime\application\resources\branding\icon.ico"
!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "WordFunc.nsh"
!include "FileFunc.nsh"
!include "nsDialogs.nsh"
!ifdef ONLINE_UPDATE
  SilentInstall silent
!endif
!include "${COMPONENT_PAYLOAD}"

Name "${PRODUCT_NAME}"
OutFile "${OUTPUT}"
InstallDir "${DEFAULT_INSTALL_DIRECTORY}"
RequestExecutionLevel user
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
Var InstallHome
!ifndef ONLINE_UPDATE
Var ProgramLocation
Var HomeLocation
!endif
!define INSTALL_RECORD "Software\Microsoft\Windows\CurrentVersion\Uninstall\${PRODUCT_NAME}"
!ifdef ONLINE_UPDATE
Var UpdateRoot
Var UpdateId
Var UpdateHome
Var UpdateAccepted
Var UpdateDataMigration
Var TrialStarted
Var RollingBack
Var UpdateFailure
Var UpdateWhenIdle
Var RestartOriginalDesktop
!endif

; 只替换这些程序资产；Home、工作区和安装目录中的其它文件均不参与。
!macro ProgramEntries ACTION
  !insertmacro ${ACTION} "launcher" "directory"
  !insertmacro ${ACTION} "runtime" "directory"
  !insertmacro ${ACTION} "Backyard.exe" "file"
  !insertmacro ${ACTION} "BackyardDoctor.exe" "file"
  !insertmacro ${ACTION} "bkyd.cmd" "file"
  !insertmacro ${ACTION} "backyard-doctor.cmd" "file"
  !insertmacro ${ACTION} "README.txt" "file"
  !insertmacro ${ACTION} "Uninstall.exe" "file"
!macroend

!macro LogFunction PREFIX
Function ${PREFIX}LogMessage
  Exch $0
  Push $1
  DetailPrint "$0"
  FileOpen $1 "$TEMP\${PRODUCT_NAME}-install.log" a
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
      ${If} $RollingBack != 1
        StrCpy $UpdateFailure "${MESSAGE}"
      ${EndIf}
      ${If} $UpdateAccepted != 1
      ${OrIf} $RollingBack == 1
        MessageBox MB_ICONSTOP|MB_OK "${MESSAGE}$\r$\n安装日志：$TEMP\${PRODUCT_NAME}-install.log"
      ${EndIf}
    !else
      MessageBox MB_ICONSTOP|MB_OK "${MESSAGE}$\r$\n安装日志：$TEMP\${PRODUCT_NAME}-install.log" /SD IDOK
    !endif
  !else
    MessageBox MB_ICONSTOP|MB_OK "${MESSAGE}$\r$\n安装日志：$TEMP\${PRODUCT_NAME}-install.log" /SD IDOK
  !endif
  Abort
!macroend

!macro DescribeDesktopCloseFailure STATUS
  ; nsExec 输出可能采用不同的代码页，界面按退出回执编码显示原因。
  ${If} ${STATUS} == 20
    StrCpy $1 "未找到当前 Home 的桌面实例。请从对应实例的托盘退出后重试。"
  ${ElseIf} ${STATUS} == 21
    StrCpy $1 "工作台没有同意关闭。请处理未保存内容或关闭确认，然后重试。"
  ${ElseIf} ${STATUS} == 22
    StrCpy $1 "关闭前保存工作台状态失败。请检查客户端错误后重试。"
  ${ElseIf} ${STATUS} == 23
    StrCpy $1 "桌面已确认接收退出请求，但仍未关闭。请检查客户端。"
  ${ElseIf} ${STATUS} == 24
    StrCpy $1 "未收到桌面确认。请从托盘退出后重试。"
  ${Else}
    StrCpy $1 "Backyard 客户端未退出（${STATUS}）。"
  ${EndIf}
!macroend

!macro SelectComponent KEY DIGEST
  ; 同版修复重新解包，即使组件清单仍然匹配。
  ${If} $PreviousInstall != ""
  ${AndIf} $PreviousVersion != "${VERSION}"
    ReadINIStr $0 "$INSTDIR\runtime\.backyard-components.ini" "sha256-v1" "${KEY}"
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
  nsExec::ExecToStack /TIMEOUT=130000 '"$LifecycleNode" "$LifecycleScript" "$INSTDIR" --preview-upgrade "$TEMP\${PRODUCT_NAME}-install.log"'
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

Function RequireCurrentUserToken
  System::Call 'kernel32::GetCurrentProcess() p .r0'
  System::Call 'advapi32::OpenProcessToken(p r0, i 8, *p .r1) i .r2'
  ${If} $2 == 0
    !insertmacro Fail "" "无法读取当前用户的安装权限。"
  ${EndIf}
  ; TokenElevationTypeFull 表示进程正在使用通过 UAC 提升后的令牌。
  System::Call 'advapi32::GetTokenInformation(p r1, i 18, *i .r0, i 4, *i .r3) i .r2'
  System::Call 'kernel32::CloseHandle(p r1)'
  ${If} $2 == 0
    !insertmacro Fail "" "无法验证当前用户的安装权限。"
  ${EndIf}
  ${If} $0 == 2
    !insertmacro Fail "" "请用当前用户直接打开安装包，勿选择以管理员身份运行。"
  ${EndIf}
FunctionEnd

!macro ReadInstallHome PREFIX
Function ${PREFIX}ReadInstallHome
  ClearErrors
  FileOpen $0 "$INSTDIR\runtime\.backyard-install-home" r
  ${IfNot} ${Errors}
    FileReadUTF16LE $0 $InstallHome
    FileClose $0
  ${EndIf}
  ClearErrors
FunctionEnd
!macroend
!insertmacro ReadInstallHome ""
!insertmacro ReadInstallHome "un."

Function .onInit
  SetRegView 64
  SetShellVarContext current
  ReadRegStr $PreviousInstall HKCU "${INSTALL_RECORD}" "InstallLocation"
  ${If} $PreviousInstall == ""
    ReadRegStr $0 HKLM "${INSTALL_RECORD}" "InstallLocation"
    ${If} $0 != ""
      !insertmacro Fail "" "检测到旧的系统级安装：$0。请先从 Windows 设置卸载旧版程序。原 Home 和工作区保留，可在重新安装时继续使用。"
    ${EndIf}
  ${EndIf}
  Call RequireCurrentUserToken
  Call AcquireInstallationMutex
  ${If} $PreviousInstall != ""
    StrCpy $INSTDIR $PreviousInstall
    ReadRegStr $PreviousVersion HKCU "${INSTALL_RECORD}" "DisplayVersion"
    ${VersionCompare} $PreviousVersion "${VERSION}" $0
    ${If} $0 == 1
      Push "拒绝降级：已安装 $PreviousVersion，请求 ${VERSION}"
      Call LogMessage
      MessageBox MB_ICONSTOP|MB_OK "已安装 $PreviousVersion，不能用 ${VERSION} 覆盖较新版本。" /SD IDOK
      SetErrorLevel 1638
      Quit
    ${EndIf}
  ${EndIf}
  ${If} $PreviousInstall == ""
    StrCpy $InstallHome "${DEFAULT_HOME_DIRECTORY}"
    ${GetParameters} $0
    ClearErrors
    ${GetOptions} $0 "/BACKYARD_HOME=" $1
    ${IfNot} ${Errors}
      StrCpy $InstallHome $1
    ${EndIf}
  ${Else}
    Call ReadInstallHome
    ${If} $InstallHome == ""
      !insertmacro Fail "" "按用户安装缺少 Home 登记，原程序保留。"
    ${EndIf}
  ${EndIf}
  Push "开始安装 ${VERSION}：$INSTDIR"
  Call LogMessage
  !ifdef ONLINE_UPDATE
    ; 更新工作进程的就绪核对使用系统 PowerShell。
    System::Call 'kernel32::SetEnvironmentVariableW(w "PATH", w "$WINDIR\System32;$WINDIR\System32\WindowsPowerShell\v1.0")'
    ${GetParameters} $0
    ${GetOptions} $0 "/BACKYARD_UPDATE=" $UpdateId
    StrCpy $0 $UpdateId
    ; RPC 将 UUID 写入调用者提供的 16 字节缓冲区。
    System::Alloc 16
    Pop $1
    System::Call 'rpcrt4::UuidFromStringW(w r0, p r1) i .r2'
    System::Free $1
    ${If} $2 != 0
    ${OrIf} $PreviousInstall == ""
      !insertmacro Fail "" "增量执行器必须由已安装的 Backyard 受保护入口启动。"
    ${EndIf}
    StrCpy $4 "$INSTDIR\.backyard-updates\$UpdateId"
    ReadINIStr $0 "$4\transaction.ini" "transaction" "id"
    ReadINIStr $1 "$4\transaction.ini" "transaction" "to"
    ReadINIStr $2 "$4\transaction.ini" "transaction" "from"
    ReadINIStr $3 "$INSTDIR\runtime\.backyard-components.ini" "installation" "generation"
    ${If} $0 != $UpdateId
    ${OrIf} $1 != "${VERSION}"
    ${OrIf} $2 != $3
    ${OrIf} $2 == ""
      !insertmacro Fail "" "安装代次变化或增量暂存不存在，原程序未修改。"
    ${EndIf}
    ReadINIStr $UpdateHome "$4\transaction.ini" "transaction" "home"
    ReadINIStr $UpdateWhenIdle "$4\transaction.ini" "transaction" "when_idle"
    ${If} $UpdateHome != $InstallHome
      !insertmacro Fail "" "暂存更新的 Home 与当前安装登记不同。"
    ${EndIf}
    StrCpy $UpdateRoot $4
    System::Call 'kernel32::SetEnvironmentVariableW(w "BACKYARD_HOME", w "$UpdateHome")'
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
  nsExec::ExecToStack /TIMEOUT=300000 '"$UpdateRoot\node.exe" "$PLUGINSDIR\update-worker.mjs" --worker ${PHASE} "$INSTDIR" "$UpdateRoot" "$TEMP\${PRODUCT_NAME}-install.log"'
  Pop $0
  Pop $1
  Push "$1"
  Call LogMessage
!macroend

Function ReleaseUpdateStaging
  ; 留下结算凭证；仍被系统占用的执行器随下次更新回收。
  Delete "$UpdateRoot\node.exe"
  Delete "$UpdateRoot\install.exe"
  Delete "$UpdateRoot\ready.json"
  Delete "$UpdateRoot\transaction.ini"
  Delete "$UpdateRoot\receipt-plan.json"
  ClearErrors
FunctionEnd
!macro StopOwnedLauncher
  nsExec::ExecToStack /TIMEOUT=180000 '"$UpdateRoot\node.exe" "$PLUGINSDIR\windows-lifecycle.mjs" "$INSTDIR" --stop "$TEMP\${PRODUCT_NAME}-install.log"'
  Pop $0
  Pop $1
  Push "$1"
  Call LogMessage
!macroend

Function CloseUpdateDesktop
  ; 向原 Electron 实例请求正常退出，并等待其保存工作台状态和释放程序文件。
  Call CheckDesktopFiles
  ${If} $3 == 0
  ${AndIf} $0 == 0
    Return
  ${EndIf}
  ${If} $3 != 234
    !insertmacro Fail "" "无法检查桌面文件占用（$3），原程序保留。"
  ${EndIf}
  ${If} $UpdateWhenIdle == 1
  ${AndIf} $TrialStarted != 1
    Call WaitForUpdateDesktopRelease
    Return
  ${EndIf}
  ${If} $TrialStarted == 1
    !insertmacro UpdateWorker "close-trial"
  ${Else}
    !insertmacro UpdateWorker "close-desktop"
  ${EndIf}
  ${If} $0 != 0
    ${If} $RollingBack == 1
      StrCpy $UpdateFailure "$UpdateFailure$\r$\n试启动桌面尚未确认退出（$0）。两版程序和安装事务已保留，请查看安装日志。"
      Return
    ${EndIf}
    !insertmacro DescribeDesktopCloseFailure "$0"
    !insertmacro Fail "" "$1"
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

Function CheckWritableDirectory
  Exch $0
  ${GetRoot} "$0" $1
  System::Call 'kernel32::GetDriveTypeW(w "$1\") i .r2'
  ${If} $2 != 3
  ${OrIf} $0 == $1
  ${OrIf} $0 == "$1\"
    !insertmacro Fail "" "请选择本机固定磁盘上的目录：$0"
  ${EndIf}
  StrCpy $3 $0
  ${DoWhile} $3 != $1
    System::Call 'kernel32::GetFileAttributesW(w r3) i .r2'
    ${If} $2 != -1
      IntOp $2 $2 & 0x400
      ${If} $2 != 0
        !insertmacro Fail "" "请选择实际目录。安装位置不可通过联接或符号链接重定向：$3"
      ${EndIf}
      ; 逐级核对已存在的父目录，短路径也必须满足同一规则。
      System::Call 'kernel32::GetLongPathNameW(w r3, w .r4, i ${NSIS_MAX_STRLEN}) i .r2'
      ${If} $2 == 0
      ${OrIf} $2 >= ${NSIS_MAX_STRLEN}
        !insertmacro Fail "" "无法确认目录：$3"
      ${EndIf}
      ${If} $4 == "$WINDIR"
      ${OrIf} $4 == "$PROGRAMFILES32"
      ${OrIf} $4 == "$PROGRAMFILES64"
        !insertmacro Fail "" "禁止安装到 Windows 或 Program Files：$0。请选择当前用户目录或其他可写的本机磁盘位置。"
      ${EndIf}
    ${EndIf}
    ${GetParent} "$3" $3
  ${LoopUntil} $3 == ""
  ClearErrors
  CreateDirectory "$0"
  ${If} ${Errors}
    !insertmacro Fail "" "当前用户无法创建此目录：$0。请选择其他位置。"
  ${EndIf}
  GetTempFileName $2 "$0"
  ${If} ${Errors}
    !insertmacro Fail "" "当前用户无法在此目录创建文件：$0。请选择其他位置。"
  ${EndIf}
  ${GetParent} "$2" $3
  ${If} $3 != $0
    ${If} $2 != ""
      Delete "$2"
    ${EndIf}
    !insertmacro Fail "" "当前用户无法在此目录创建文件：$0。请选择其他位置。"
  ${EndIf}
  Rename "$2" "$2.backyard"
  ${If} ${Errors}
    Delete "$2"
    !insertmacro Fail "" "当前用户无法在此目录重命名文件：$0。请选择其他位置。"
  ${EndIf}
  Delete "$2.backyard"
  ${If} ${Errors}
    !insertmacro Fail "" "当前用户无法在此目录删除文件：$0。请选择其他位置。"
  ${EndIf}
  Pop $0
FunctionEnd

Function ValidateUserDirectories
  ${GetRoot} "$InstallHome" $0
  StrCpy $1 $InstallHome 3
  ${If} $0 == ""
  ${OrIf} $1 != "$0\"
    !insertmacro Fail "" "请为 Backyard Home 输入本机绝对路径。"
  ${EndIf}
  ; Win32 长路径解析允许首装的目录尚未创建。
  System::Call 'kernel32::GetFullPathNameW(w "$INSTDIR", i ${NSIS_MAX_STRLEN}, w .r0, p 0) i .r1'
  ${If} $1 == 0
  ${OrIf} $1 >= ${NSIS_MAX_STRLEN}
    !insertmacro Fail "" "无法解析程序安装目录：$INSTDIR"
  ${EndIf}
  StrCpy $1 $0 1 -1
  ${If} $1 == "\"
    StrCpy $0 $0 -1
  ${EndIf}
  StrCpy $INSTDIR $0
  System::Call 'kernel32::GetFullPathNameW(w "$InstallHome", i ${NSIS_MAX_STRLEN}, w .r0, p 0) i .r1'
  ${If} $1 == 0
  ${OrIf} $1 >= ${NSIS_MAX_STRLEN}
    !insertmacro Fail "" "无法解析 Backyard Home：$InstallHome"
  ${EndIf}
  StrCpy $1 $0 1 -1
  ${If} $1 == "\"
    StrCpy $0 $0 -1
  ${EndIf}
  StrCpy $InstallHome $0
  ${GetRoot} "$WINDIR" $0
  ${GetRoot} "$INSTDIR" $1
  ${If} $0 == $1
    StrLen $0 "$PROFILE\"
    StrLen $1 "$LOCALAPPDATA\"
    StrCpy $2 "$INSTDIR\" $0
    StrCpy $3 "$INSTDIR\" $1
    ${If} $2 != "$PROFILE\"
    ${AndIf} $3 != "$LOCALAPPDATA\"
      !insertmacro Fail "" "系统盘只允许安装到当前用户目录：$INSTDIR。也可选择其他可写的本机磁盘。"
    ${EndIf}
  ${EndIf}
  StrLen $0 "$INSTDIR\"
  StrLen $1 "$InstallHome\"
  StrCpy $2 "$InstallHome\" $0
  StrCpy $3 "$INSTDIR\" $1
  ${If} $2 == "$INSTDIR\"
  ${OrIf} $3 == "$InstallHome\"
    !insertmacro Fail "" "程序目录与 Backyard Home 必须彼此独立。"
  ${EndIf}
  Push "$INSTDIR"
  Call CheckWritableDirectory
  Push "$InstallHome"
  Call CheckWritableDirectory
FunctionEnd

!ifndef ONLINE_UPDATE
Function RefreshInstallLocations
  ${NSD_SetText} $ProgramLocation "$INSTDIR"
  ${NSD_SetText} $HomeLocation "$InstallHome"
FunctionEnd

!macro InstallLocationPicker FUNCTION DIRECTORY PROMPT CHILD
Function ${FUNCTION}
  Pop $0
  StrCpy $1 "${DIRECTORY}"
  ; 默认目录可能尚不存在，从最近已存在的父目录开始选择。
  ${While} $1 != ""
    ${If} ${FileExists} "$1\*"
      ${ExitWhile}
    ${EndIf}
    ${GetParent} "$1" $1
  ${EndWhile}
  nsDialogs::SelectFolderDialog "${PROMPT}" "$1"
  Pop $0
  ${If} $0 != "error"
  ${AndIf} $0 != ""
    !if "${CHILD}" != ""
      ${GetFileName} "$0" $1
      ${If} $1 != "${CHILD}"
        StrCpy $1 $0 1 -1
        ${If} $1 != "\"
          StrCpy $0 "$0\"
        ${EndIf}
        StrCpy $0 "$0${CHILD}"
      ${EndIf}
    !endif
    StrCpy ${DIRECTORY} "$0"
    Call RefreshInstallLocations
  ${EndIf}
FunctionEnd
!macroend
!insertmacro InstallLocationPicker PickProgramLocation $INSTDIR "选择程序的上级文件夹" "${PRODUCT_NAME}"
!insertmacro InstallLocationPicker PickHomeLocation $InstallHome "选择配置和全局数据的上级文件夹" "${PRODUCT_HOME}"
!insertmacro InstallLocationPicker PickExistingHomeLocation $InstallHome "选择已有的配置和全局数据目录" ""

Function RestoreInstallLocations
  Pop $0
  StrCpy $INSTDIR "${DEFAULT_INSTALL_DIRECTORY}"
  StrCpy $InstallHome "${DEFAULT_HOME_DIRECTORY}"
  Call RefreshInstallLocations
FunctionEnd

Function ShowInstallLocations
  ${If} $PreviousInstall == ""
    StrCpy $1 "选择上级文件夹后，下方会显示完整路径。"
  ${Else}
    StrCpy $1 "升级或修复将沿用已登记的位置。"
  ${EndIf}
  !insertmacro MUI_HEADER_TEXT "安装位置" "$1"
  nsDialogs::Create 1018
  Pop $0
  ${If} $0 == "error"
    Push "无法打开安装位置页面。"
    Call LogMessage
    MessageBox MB_ICONSTOP|MB_OK "无法打开安装位置页面。请重新运行安装器。"
    SetErrorLevel 1
    Quit
  ${EndIf}

  ${NSD_CreateLabel} 0 6u 72% 12u "程序目录"
  Pop $0
  ${If} $PreviousInstall == ""
    ${NSD_CreateButton} 76% 2u 24% 16u "更改程序位置…"
    Pop $0
    ${NSD_OnClick} $0 PickProgramLocation
  ${EndIf}
  ${NSD_CreateText} 0 23u 100% 14u ""
  Pop $ProgramLocation
  ${NSD_Edit_SetReadOnly} $ProgramLocation 1

  ${NSD_CreateLabel} 0 50u 72% 12u "配置和全局数据（Backyard Home）"
  Pop $0
  ${If} $PreviousInstall == ""
    ${NSD_CreateButton} 76% 46u 24% 16u "更改数据位置…"
    Pop $0
    ${NSD_OnClick} $0 PickHomeLocation
  ${EndIf}
  ${NSD_CreateText} 0 67u 100% 14u ""
  Pop $HomeLocation
  ${NSD_Edit_SetReadOnly} $HomeLocation 1

  ${If} $PreviousInstall == ""
    ${NSD_CreateButton} 0 95u 42% 16u "使用已有数据目录…"
    Pop $0
    ${NSD_OnClick} $0 PickExistingHomeLocation
    ${NSD_CreateButton} 76% 95u 24% 16u "恢复默认"
    Pop $0
    ${NSD_OnClick} $0 RestoreInstallLocations
  ${EndIf}
  Call RefreshInstallLocations
  nsDialogs::Show
FunctionEnd

Function ApplyInstallLocations
  Call ValidateInstallationDirectory
  Call ValidateUserDirectories
FunctionEnd
!endif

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
  ${If} ${FileExists} "${DIRECTORY}\${PRODUCT_NAME}.lnk"
    CreateDirectory "$PLUGINSDIR\${BACKUP}"
    CopyFiles /SILENT "${DIRECTORY}\${PRODUCT_NAME}.lnk" "$PLUGINSDIR\${BACKUP}"
  ${EndIf}
!macroend

!macro RestoreLaunchShortcut DIRECTORY BACKUP
  ${If} ${FileExists} "$PLUGINSDIR\${BACKUP}\${PRODUCT_NAME}.lnk"
    CopyFiles /SILENT "$PLUGINSDIR\${BACKUP}\${PRODUCT_NAME}.lnk" "${DIRECTORY}"
  ${Else}
    Delete "${DIRECTORY}\${PRODUCT_NAME}.lnk"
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
      ${If} $0 != 0
        Return
      ${EndIf}
      !insertmacro StopOwnedLauncher
      ${If} $0 != 0
        Push "试启动进程仍在使用新版，保留原程序与安装事务 $UpdateRoot。"
        Call LogMessage
        Return
      ${EndIf}
      Call RequireProgramFilesReleased
      ${If} $UpdateDataMigration == 1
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
        !insertmacro RestoreLaunchShortcut "$SMPROGRAMS" "start-menu"
        !insertmacro RestoreLaunchShortcut "$DESKTOP" "desktop"
        ${If} ${Errors}
          MessageBox MB_ICONSTOP|MB_OK "未能完整恢复旧版快捷方式。请从安装目录启动原程序。" /SD IDOK
        ${EndIf}
      ${EndIf}
      WriteRegStr HKCU "${INSTALL_RECORD}" "DisplayVersion" "$PreviousVersion"
      WriteRegStr HKCU "${INSTALL_RECORD}" "InstallLocation" "$PreviousInstall"
    ${Else}
      DeleteRegKey HKCU "${INSTALL_RECORD}"
      Delete "$DESKTOP\${PRODUCT_NAME}.lnk"
      Delete "$SMPROGRAMS\${PRODUCT_NAME}.lnk"
      Delete "$SMPROGRAMS\${PRODUCT_NAME}\${PRODUCT_NAME} Doctor.lnk"
      RMDir "$SMPROGRAMS\${PRODUCT_NAME}"
    ${EndIf}
  ${EndIf}
  ${If} $Incoming != ""
    RMDir /r "$Incoming"
  ${EndIf}
  !ifdef ONLINE_UPDATE
    ${If} $UpdateAccepted == 1
      !insertmacro UpdateWorker "rollback"
      ${If} $0 == 0
        Call ReleaseUpdateStaging
        ${If} $RestartOriginalDesktop == 1
          StrCpy $LaunchPath "$INSTDIR\runtime\desktop\backyard.exe"
          StrCpy $LaunchArguments "--installed-tray --show-client"
          Call StartApplication
        ${EndIf}
      ${EndIf}
    ${EndIf}
  !endif
FunctionEnd

Function .onInstFailed
  Call RollbackInstallation
  !ifdef ONLINE_UPDATE
    ${If} $UpdateFailure != ""
      ${If} $UpdateRoot != ""
        ClearErrors
        FileOpen $0 "$UpdateRoot\error.txt" w
        ${IfNot} ${Errors}
          FileWriteUTF16LE /BOM $0 "$UpdateFailure"
          FileClose $0
        ${EndIf}
      ${EndIf}
      ${If} $UpdateAccepted == 1
        MessageBox MB_ICONSTOP|MB_OK "$UpdateFailure$\r$\n安装日志：$TEMP\${PRODUCT_NAME}-install.log"
      ${ElseIf} $UpdateRoot != ""
        ; 安装主段失败但尚未提交事务时，释放准备文件，保留错误给原窗口。
        ${IfNot} ${FileExists} "$INSTDIR\.backyard-updates\active.json"
          Call ReleaseUpdateStaging
        ${EndIf}
      ${EndIf}
    ${EndIf}
  !endif
FunctionEnd

Function StartApplication
  ; 由原生启动器委托交互桌面 Shell 启动。
  System::Call 'kernel32::SetEnvironmentVariableW(w "BACKYARD_NO_PAUSE", w "1")'
  nsExec::ExecToLog '"$INSTDIR\Backyard.exe" --installer-launch "$LaunchPath" "$LaunchArguments"'
  Pop $0
  ${If} $0 != 0
    MessageBox MB_ICONSTOP|MB_OK "程序已安装，但启动失败（$0）。请从桌面快捷方式重试。" /SD IDOK
    SetErrorLevel 1
  ${EndIf}
FunctionEnd

VIProductVersion "${VERSION}.0"
VIAddVersionKey "ProductName" "${PRODUCT_NAME}"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "FileDescription" "${PRODUCT_NAME} Windows Installer"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "LegalCopyright" "Backyard"

!define MUI_ABORTWARNING
!define MUI_CUSTOMFUNCTION_ABORT RollbackInstallation
!insertmacro MUI_PAGE_WELCOME
!ifndef ONLINE_UPDATE
Page custom ShowInstallLocations ApplyInstallLocations
!endif
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_FUNCTION StartApplication
!define MUI_FINISHPAGE_RUN_TEXT "启动 ${PRODUCT_NAME}"
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_LANGUAGE "SimpChinese"

Section "${PRODUCT_NAME}" MainSection
  !ifndef ONLINE_UPDATE
  ; 交互安装已在离开位置页时校验，其余入口在这里校验。
  ${If} ${Silent}
  !endif
    Call ValidateInstallationDirectory
    Call ValidateUserDirectories
  !ifndef ONLINE_UPDATE
  ${EndIf}
  !endif
  ${If} $PreviousInstall == ""
    !insertmacro ProgramEntries RejectUnregisteredEntry
  ${EndIf}
  ${If} ${FileExists} "$INSTDIR\.backyard-previous\*"
    !insertmacro Fail "" "检测到上次安装的旧程序副本，请先处理 $INSTDIR\.backyard-previous。"
  ${EndIf}
  ${If} ${FileExists} "$INSTDIR\.backyard-incoming\*"
    !insertmacro Fail "" "检测到上次安装的待安装目录，请先处理 $INSTDIR\.backyard-incoming。"
  ${EndIf}
  !ifndef ONLINE_UPDATE
    ${If} $PreviousInstall != ""
      MessageBox MB_ICONQUESTION|MB_OKCANCEL|MB_DEFBUTTON2 "升级会关闭正在运行的 Backyard 客户端和后台服务。是否继续？" /SD IDOK IDOK confirmed
      SetErrorLevel 1602
      Abort
      confirmed:
    ${EndIf}
  !endif
  StrCpy $Incoming "$INSTDIR\.backyard-incoming"
  StrCpy $Backup "$INSTDIR\.backyard-previous"
  InitPluginsDir
  !ifdef COMPONENT_EXTRACT_DIR
    SetOutPath "$PLUGINSDIR"
    ClearErrors
    File "${COMPONENT_EXTRACT_DIR}\extract.mjs"
    File "${COMPONENT_EXTRACT_DIR}\payload.json"
    ${If} ${Errors}
      !insertmacro Fail "" "无法释放组件解包器，原程序未修改。"
    ${EndIf}
  !endif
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
  WriteINIStr "$Incoming\runtime\.backyard-components.ini" "installation" "generation" "$0"
  ${If} ${Errors}
    !insertmacro Fail "" "无法登记安装代次，原程序未修改。"
  ${EndIf}
  ClearErrors
  FileOpen $0 "$Incoming\runtime\.backyard-install-home" w
  FileWriteUTF16LE $0 "$InstallHome"
  FileClose $0
  ${If} ${Errors}
    !insertmacro Fail "" "无法写入安装的 Home 目录，原程序未修改。"
  ${EndIf}
  System::Call 'kernel32::SetEnvironmentVariableW(w "BACKYARD_HOME", w "$InstallHome")'
  SetOutPath "$PLUGINSDIR"
  File /oname=windows-lifecycle.mjs "${__FILEDIR__}\windows-lifecycle.mjs"
  System::Call 'kernel32::SetEnvironmentVariableW(w "BACKYARD_NO_PAUSE", w "1")'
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
      StrCpy $RestartOriginalDesktop 1
      ${If} $UpdateWhenIdle == 1
        nsExec::ExecToStack /TIMEOUT=210000 '"$LifecycleNode" "$LifecycleScript" "$INSTDIR" --stop-when-idle "$TEMP\${PRODUCT_NAME}-install.log"'
        Pop $0
        Pop $1
        Push "$1"
        Call LogMessage
        ${If} $0 == 25
          StrCpy $RestartOriginalDesktop 0
          Push "后台仍有任务或资源在用，推迟自动更新。"
          Call LogMessage
          Abort
        ${EndIf}
      ${Else}
        Call RequestLauncherStop
      ${EndIf}
      ${If} $0 != 0
        !insertmacro Fail "" "后台未确认停止（$0），原程序未替换。详见安装日志。"
      ${EndIf}
      Call RequireProgramFilesReleased
      !insertmacro UpdateWorker "before-trial"
      ${If} $0 == 10
        StrCpy $UpdateDataMigration 1
      ${ElseIf} $0 != 0
        !insertmacro Fail "" "停旧后数据预检失败（$0），原程序未替换。详见安装日志。"
      ${EndIf}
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

  StrCpy $LaunchPath "$INSTDIR\Backyard.exe"
  StrCpy $LaunchArguments ""
  ${If} ${FileExists} "$INSTDIR\runtime\desktop\backyard.exe"
    StrCpy $LaunchPath "$INSTDIR\runtime\desktop\backyard.exe"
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
    !insertmacro SaveLaunchShortcut "$SMPROGRAMS" "start-menu"
    !insertmacro SaveLaunchShortcut "$DESKTOP" "desktop"
    ${If} ${Errors}
      !insertmacro Fail "" "无法备份快捷方式，恢复原程序。"
    ${EndIf}
    StrCpy $ShortcutsChanged 1
  ${EndIf}
  CreateDirectory "$SMPROGRAMS\${PRODUCT_NAME}"
  CreateShortCut "$SMPROGRAMS\${PRODUCT_NAME}.lnk" "$LaunchPath" "$LaunchArguments" "$LaunchPath" 0
  CreateShortCut "$SMPROGRAMS\${PRODUCT_NAME}\${PRODUCT_NAME} Doctor.lnk" "$INSTDIR\BackyardDoctor.exe" "--json" "$INSTDIR\BackyardDoctor.exe" 0
  CreateShortCut "$DESKTOP\${PRODUCT_NAME}.lnk" "$LaunchPath" "$LaunchArguments" "$LaunchPath" 0
  WriteRegStr HKCU "${INSTALL_RECORD}" "DisplayName" "${PRODUCT_NAME}"
  WriteRegStr HKCU "${INSTALL_RECORD}" "DisplayIcon" '"$INSTDIR\Backyard.exe",0'
  WriteRegStr HKCU "${INSTALL_RECORD}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${INSTALL_RECORD}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${INSTALL_RECORD}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegDWORD HKCU "${INSTALL_RECORD}" "NoModify" 1
  WriteRegDWORD HKCU "${INSTALL_RECORD}" "NoRepair" 1
  ${If} ${Errors}
    !insertmacro Fail "" "快捷方式或安装记录写入失败，恢复原程序。"
  ${EndIf}
  !ifdef ONLINE_UPDATE
    !insertmacro UpdateWorker "commit"
    ${If} $0 != 0
      !insertmacro Fail "" "新版安装未能确认，将恢复原程序。"
    ${EndIf}
    Call ReleaseUpdateStaging
    Push "在线安装就绪并已提交：${VERSION} ($UpdateId)"
    Call LogMessage
  !endif
  StrCpy $Replacing ""
  ; 旧启动项在安装提交后退休，通知复用开始菜单根目录的启动项。
  IfFileExists "$SMPROGRAMS\${PRODUCT_NAME}\${PRODUCT_NAME}.lnk" 0 +2
  Delete "$SMPROGRAMS\${PRODUCT_NAME}\${PRODUCT_NAME}.lnk"
  Push "$Backup"
  StrCpy $RemovalFailed 0
  Call RemoveProgramTree
  RMDir "$Backup"
  RMDir /r "$Incoming"
  ${If} $RemovalFailed == 1
    !ifdef ONLINE_UPDATE
      MessageBox MB_ICONEXCLAMATION|MB_OK "已更新到 Backyard ${VERSION}，旧程序清理未完成：$Backup。"
    !else
      MessageBox MB_ICONEXCLAMATION|MB_OK "新版已安装，旧程序清理未完成：$Backup。用户数据未删除。" /SD IDOK
    !endif
  !ifdef ONLINE_UPDATE
  ${ElseIf} $UpdateWhenIdle != 1
    MessageBox MB_ICONINFORMATION|MB_OK "已更新到 Backyard ${VERSION}。"
  !endif
  ${EndIf}
SectionEnd

Function un.onInit
  SetRegView 64
  SetShellVarContext current
  ReadRegStr $PreviousInstall HKCU "${INSTALL_RECORD}" "InstallLocation"
  ${If} $PreviousInstall == ""
  ${OrIf} $PreviousInstall != $INSTDIR
    !insertmacro Fail "un." "卸载路径与当前用户登记的 Backyard 安装不同。"
  ${EndIf}
  Call un.AcquireInstallationMutex
  Call un.ReadInstallHome
  ${If} $InstallHome == ""
    !insertmacro Fail "un." "按用户安装缺少 Home 登记，原程序保留。"
  ${EndIf}
  System::Call 'kernel32::SetEnvironmentVariableW(w "BACKYARD_HOME", w "$InstallHome")'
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
  Delete "$DESKTOP\${PRODUCT_NAME}.lnk"
  Delete "$SMPROGRAMS\${PRODUCT_NAME}.lnk"
  Delete "$SMPROGRAMS\${PRODUCT_NAME}\${PRODUCT_NAME}.lnk"
  Delete "$SMPROGRAMS\${PRODUCT_NAME}\${PRODUCT_NAME} Doctor.lnk"
  RMDir "$SMPROGRAMS\${PRODUCT_NAME}"
  DeleteRegKey HKCU "${INSTALL_RECORD}"
  !ifdef TOAST_ACTIVATOR
    DeleteRegKey HKCU "Software\Classes\CLSID\${TOAST_ACTIVATOR}"
  !endif
  RMDir "$INSTDIR"
SectionEnd
