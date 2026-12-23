from __future__ import annotations

import base64
import os
import shlex

from langchain_core.tools import ToolException

_POWERSHELL_NAMES = {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}


def _windows_shell_name(executable: str) -> str:
    return executable.replace("\\", "/").rsplit("/", maxsplit=1)[-1].lower()


def windows_shell_argv(shell: str | None) -> tuple[str, ...]:
    executable = shell or os.environ.get("COMSPEC") or "cmd.exe"
    name = _windows_shell_name(executable)
    if name in _POWERSHELL_NAMES:
        return (executable, "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass")
    if name in {"cmd", "cmd.exe"}:
        return (executable,)
    raise ToolException(
        "Windows 终端暂不支持该 shell；请使用 cmd.exe、powershell.exe 或 pwsh.exe: "
        f"{executable}"
    )


def _build_terminal_input(
    *,
    command_text: str,
    shell_executable: str | None,
    login: bool,
    start_marker: str,
    done_marker: str,
) -> str:
    if os.name == "nt":
        if shell_executable is None:
            raise ValueError("Windows 终端输入需要已选定的 Shell")
        if _windows_shell_name(shell_executable) in _POWERSHELL_NAMES:
            # 在已运行的 PowerShell 中求值。只编码用户脚本，执行标记留给 PTY owner 识别。
            payload = base64.b64encode(command_text.encode("utf-8")).decode("ascii")
            return (
                f"Write-Output '{start_marker}'; "
                "$global:LASTEXITCODE = 0; "
                "try { "
                "& ([scriptblock]::Create([Text.Encoding]::UTF8.GetString("
                f"[Convert]::FromBase64String('{payload}')))); "
                "$ok = $?; $rc = $LASTEXITCODE; if (-not $ok -and $rc -eq 0) { $rc = 1 } "
                "} catch { [Console]::Error.WriteLine($_.ToString()); $rc = 1 }; "
                f"Write-Output ('{done_marker}:' + ([long]$rc -band 4294967295L))\r"
            )
        # CMD 先解析复合输入，命令等待输入时也不会消费另起一行的回执。
        command_line = command_text.rstrip("\r\n")
        return f"echo {start_marker}\r\n{command_line} & call echo {done_marker}:%%ERRORLEVEL%%\r"

    executable = shlex.quote(shell_executable) if shell_executable else '"${SHELL:-/bin/bash}"'
    shell_mode = "-lc" if login else "-c"
    if login:
        # 登录配置可能重设 PATH。用创建当前 PTY 时交付的发行资产路径。
        command_text = (
            'test -z "$BACKYARD_TERMINAL_TOOLS_DIR" || export PATH="$BACKYARD_TERMINAL_TOOLS_DIR:$PATH"; '
            + command_text
        )
    return (
        f"printf '\\n{start_marker}\\n'; "
        f"{executable} {shell_mode} {shlex.quote(command_text)}; "
        f"__backyard_rc=$?; printf '\\n{done_marker}:%s\\n' \"$__backyard_rc\"\r"
    )
