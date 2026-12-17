; 文件占用交给 OS；安装维护通过桌面及 Launcher 自己的退出入口。
!macro ProcessFunctions PREFIX
Function ${PREFIX}AcquireInstallationMutex
  System::Call 'kernel32::CreateMutexW(p 0, i 0, w "Global\BoxTeam-Installation") p.r0 ?e'
  Pop $1
  ${If} $0 == 0
    MessageBox MB_ICONSTOP|MB_OK "无法取得安装锁，Windows 错误码：$1" /SD IDOK
    SetErrorLevel 1
    Quit
  ${EndIf}
  ${If} $1 == 183
    MessageBox MB_ICONSTOP|MB_OK "另一个安装或卸载正在进行，请稍后重试。" /SD IDOK
    SetErrorLevel 1618
    Quit
  ${EndIf}
  ; 句柄由安装进程持有至退出，异常退出也由 OS 自动释放。
FunctionEnd

Function ${PREFIX}BeginRestartManager
  System::Call 'rstrtmgr::RmStartSession(*i .r0, i 0, w .r1) i .r2'
  ${If} $2 != 0
    DetailPrint "无法创建 Windows Restart Manager 会话：$2"
    !insertmacro Fail "${PREFIX}" "无法检查程序文件占用（$2），原程序保留。"
  ${EndIf}
  StrCpy $RmSession $0
FunctionEnd

Function ${PREFIX}CheckDesktopFiles
  Call ${PREFIX}BeginRestartManager
  Push "$INSTDIR\runtime\desktop\boxteam.exe"
  Call ${PREFIX}RegisterExecutable
  System::Call 'rstrtmgr::RmGetList(i $RmSession, *i .r0, *i 0 r1, p 0, *i .r2) i .r3'
  System::Call 'rstrtmgr::RmEndSession(i $RmSession) i .r1'
FunctionEnd

Function ${PREFIX}CloseInstalledDesktop
  retry:
    Call ${PREFIX}CheckDesktopFiles
    ${If} $3 == 0
    ${AndIf} $0 == 0
      Return
    ${EndIf}
    ${If} $3 != 234
      !insertmacro Fail "${PREFIX}" "无法检查桌面文件占用（$3），原程序保留。"
    ${EndIf}
    nsExec::ExecToStack /TIMEOUT=65000 '"$LifecycleNode" "$LifecycleScript" "$INSTDIR" --close-desktop'
    Pop $4
    Pop $1
    Push "$1"
    Call ${PREFIX}LogMessage
    ${If} $4 == 0
      Call ${PREFIX}CheckDesktopFiles
      ${If} $3 == 0
      ${AndIf} $0 == 0
        Return
      ${EndIf}
      StrCpy $1 "退出请求已结束，桌面文件占用检查尚未通过（$3）。"
    ${EndIf}
    ; nsExec 输出可能使用不同的 Windows 代码页，用户提示只按短退出码映射。
    ${If} $4 == 20
      StrCpy $1 "未找到当前 Home 的桌面实例。请从对应实例的托盘退出后重试。"
    ${ElseIf} $4 == 21
      StrCpy $1 "工作台没有同意关闭。请处理未保存内容或关闭确认，然后重试。"
    ${ElseIf} $4 == 22
      StrCpy $1 "关闭前保存工作台状态失败。请检查客户端错误后重试。"
    ${ElseIf} $4 == 23
      StrCpy $1 "桌面已确认接收退出请求，但仍未关闭。请检查客户端。"
    ${ElseIf} $4 == 24
      StrCpy $1 "未收到桌面确认。请从托盘退出后重试。"
    ${ElseIf} $4 != 0
      StrCpy $1 "BoxTeam 客户端未退出（$4）。"
    ${EndIf}
    Push "$1"
    Call ${PREFIX}LogMessage
    MessageBox MB_ICONEXCLAMATION|MB_RETRYCANCEL "$1$\r$\n原程序尚未替换。安装日志：$TEMP\BoxTeam-install.log" /SD IDCANCEL IDRETRY retry
    SetErrorLevel 1
    Abort
FunctionEnd

Function ${PREFIX}RequestLauncherStop
  nsExec::ExecToStack /TIMEOUT=180000 '"$LifecycleNode" "$LifecycleScript" "$INSTDIR" --stop "$TEMP\BoxTeam-install.log"'
  Pop $0
  Pop $1
  Push "$1"
  Call ${PREFIX}LogMessage
FunctionEnd

Function ${PREFIX}CloseInstalledApplications
  retry:
    Call ${PREFIX}CloseInstalledDesktop
    Call ${PREFIX}RequestLauncherStop
    ${If} $0 != 0
      StrCpy $1 "BoxTeam 后台尚未停止（$0）。"
    ${Else}
      Call ${PREFIX}CheckProgramFiles
      ${If} $3 == 0
      ${AndIf} $0 == 0
        Return
      ${EndIf}
      StrCpy $1 "仍有 $0 个进程使用此 BoxTeam 安装目录。若 BoxTeam 已关闭，请启动原版本，等托盘就绪后从托盘退出，再点重试。后台版可使用 boxteam stop。若占用来自其它实例，请先关闭相应实例。"
      Push "$1"
      Call ${PREFIX}LogMessage
    ${EndIf}
    MessageBox MB_ICONEXCLAMATION|MB_RETRYCANCEL "$1$\r$\n原程序尚未替换。安装日志：$TEMP\BoxTeam-install.log" /SD IDCANCEL IDRETRY retry
    SetErrorLevel 1
    Abort
FunctionEnd

Function ${PREFIX}CheckProgramFiles
  ; Launcher 回执确认后台退出。原生启动入口随后退出，短暂等待 OS 回收其映像句柄。
  StrCpy $4 8
  poll:
  Call ${PREFIX}BeginRestartManager
  Push "$INSTDIR\BoxTeam.exe"
  Call ${PREFIX}RegisterExecutable
  Push "$INSTDIR\BoxTeamDoctor.exe"
  Call ${PREFIX}RegisterExecutable
  Push "$INSTDIR\runtime\desktop\boxteam.exe"
  Call ${PREFIX}RegisterExecutable
  Push "$INSTDIR\runtime\node\node.exe"
  Call ${PREFIX}RegisterExecutable
  Push "$INSTDIR\runtime\python\python.exe"
  Call ${PREFIX}RegisterExecutable
  Push "$INSTDIR\runtime\chromium\chrome.exe"
  Call ${PREFIX}RegisterExecutable
  ; 正常停止后仍被其它进程占用时只拒绝替换，不替其它 Home 终止进程。
  System::Call 'rstrtmgr::RmGetList(i $RmSession, *i .r0, *i 0 r1, p 0, *i .r2) i .r3'
  System::Call 'rstrtmgr::RmEndSession(i $RmSession) i .r2'
  ${If} $3 == 234 ; ERROR_MORE_DATA：本次只查询占用数量。
  ${AndIf} $4 > 0
    Sleep 250
    IntOp $4 $4 - 1
    Goto poll
  ${EndIf}
  ${If} $3 != 0
  ${AndIf} $3 != 234
    !insertmacro Fail "${PREFIX}" "无法检查程序文件占用（$3），原程序保留。"
  ${EndIf}
FunctionEnd

Function ${PREFIX}RegisterExecutable
  Exch $0
  Push $3
  IfFileExists "$0" 0 done
  System::Call 'rstrtmgr::RmRegisterResources(i $RmSession, i 1, *w r0, i 0, p 0, i 0, p 0) i .r3'
  ${If} $3 != 0
    System::Call 'rstrtmgr::RmEndSession(i $RmSession)'
    !insertmacro Fail "${PREFIX}" "无法登记程序文件占用：$0，错误码 $3"
  ${EndIf}
  done:
  Pop $3
  Pop $0
FunctionEnd
!macroend
!insertmacro ProcessFunctions ""
!insertmacro ProcessFunctions "un."

!ifdef ONLINE_UPDATE
Function RequireProgramFilesReleased
  Call CheckProgramFiles
  ${If} $3 == 234
  ${OrIf} $0 != 0
    !insertmacro Fail "" "仍有 $0 个进程使用此 BoxTeam 安装目录。请退出相应实例后重试。"
  ${EndIf}
FunctionEnd

Function WaitForUpdateDesktopRelease
  StrCpy $4 90
  poll:
    ; Restart Manager 会在同一会话中保留已退出进程的记录，每次重新登记文件。
    Call CheckDesktopFiles
    ${If} $3 == 0
    ${AndIf} $0 == 0
      Return
    ${EndIf}
    ${If} $3 == 234 ; ERROR_MORE_DATA：仍有进程持有桌面程序。
    ${AndIf} $4 > 0
      Sleep 500
      IntOp $4 $4 - 1
      Goto poll
    ${EndIf}
    !insertmacro Fail "" "桌面未释放程序文件（$3）。请保存工作并退出 BoxTeam 后重试。"
FunctionEnd
!endif
