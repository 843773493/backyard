from __future__ import annotations

import base64
import os
import shlex

from langchain_core.tools import ToolException


def _build_posix_shell_input(
    *,
    command_text: str,
    working_directory: str | None,
    shell_executable: str | None,
    login: bool,
) -> str:
    resolved_shell_executable = (
        shlex.quote(shell_executable)
        if shell_executable
        else '"${SHELL:-/bin/bash}"'
    )
    shell_mode_flag = "-lc" if login else "-c"
    if login:
        # 登录配置可能重设 PATH。使用创建当前 PTY 时交付的发行资产路径。
        command_text = (
            'test -z "$BACKYARD_TERMINAL_TOOLS_DIR" || export PATH="$BACKYARD_TERMINAL_TOOLS_DIR:$PATH"; '
            + command_text
        )
    invocation = f"{resolved_shell_executable} {shell_mode_flag} {shlex.quote(command_text)}"
    if working_directory is None:
        return invocation
    return f"cd -- {shlex.quote(working_directory)} && {invocation}"


def _windows_shell_executable_name(shell_executable: str | None) -> str:
    configured = shell_executable or os.environ.get("COMSPEC") or "cmd.exe"
    return configured.replace("\\", "/").rsplit("/", maxsplit=1)[-1].lower()


def _quote_windows_cmd_argument(argument: str) -> str:
    if '"' in argument:
        raise ToolException("Windows 命令参数不能包含双引号")
    return f'"{argument}"'


def _windows_powershell_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _build_windows_powershell_input(
    *,
    command_text: str,
    working_directory: str | None,
    shell_executable: str,
    start_marker: str,
    done_marker: str,
) -> str:
    command_payload = base64.b64encode(command_text.encode("utf-8")).decode("ascii")
    script_lines = [
        f"Write-Output {_windows_powershell_quote(start_marker)}",
        "$backyardExitCode = 0",
        "try {",
    ]
    if working_directory is not None:
        script_lines.append(
            "  Set-Location -LiteralPath "
            f"{_windows_powershell_quote(working_directory)}"
        )
    script_lines.extend(
        [
            "  $global:LASTEXITCODE = 0",
            (
                "  $backyardCommand = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String("
                f"{_windows_powershell_quote(command_payload)}))"
            ),
            "  Invoke-Expression -Command $backyardCommand",
            "  $backyardSucceeded = $?",
            "  $backyardExitCode = [int]$LASTEXITCODE",
            "  if (-not $backyardSucceeded -and $backyardExitCode -eq 0) {",
            "    $backyardExitCode = 1",
            "  }",
            "} catch {",
            "  Write-Error $_",
            "  $backyardExitCode = 1",
            "}",
            (
                "Write-Output ("
                f"{_windows_powershell_quote(done_marker + ':')}"
                " + $backyardExitCode)"
            ),
        ]
    )
    encoded_script = base64.b64encode(
        "\n".join(script_lines).encode("utf-16le")
    ).decode("ascii")
    return (
        f"{_quote_windows_cmd_argument(shell_executable)} -NoLogo -NoProfile -NonInteractive "
        f"-ExecutionPolicy Bypass -EncodedCommand {encoded_script}\r"
    )


def _build_windows_shell_input(
    *,
    command_text: str,
    working_directory: str | None,
    shell_executable: str | None,
    start_marker: str,
    done_marker: str,
) -> str:
    shell_executable_name = _windows_shell_executable_name(shell_executable)
    resolved_shell_executable = shell_executable or os.environ.get("COMSPEC") or "cmd.exe"
    if shell_executable_name in {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}:
        return _build_windows_powershell_input(
            command_text=command_text,
            working_directory=working_directory,
            shell_executable=resolved_shell_executable,
            start_marker=start_marker,
            done_marker=done_marker,
        )
    if shell_executable_name not in {"cmd", "cmd.exe"}:
        raise ToolException(
            "Windows 终端暂不支持该 shell；请使用 cmd.exe、powershell.exe 或 pwsh.exe: "
            f"{resolved_shell_executable}"
        )

    lines = [f"echo {start_marker}"]
    if working_directory is not None:
        lines.append(f"cd /d {_quote_windows_cmd_argument(working_directory)}")
    # CMD 先解析整条复合输入；回执不排在交互程序的 PTY 输入队列中。
    command_line = command_text.rstrip("\r\n")
    command_line += f" & call echo {done_marker}:%%ERRORLEVEL%%"
    lines.append(command_line)
    return "\r\n".join(lines) + "\r"


def _build_terminal_input(
    *,
    command_text: str,
    working_directory: str | None,
    shell_executable: str | None,
    login: bool,
    start_marker: str,
    done_marker: str,
) -> str:
    if os.name == "nt":
        return _build_windows_shell_input(
            command_text=command_text,
            working_directory=working_directory,
            shell_executable=shell_executable,
            start_marker=start_marker,
            done_marker=done_marker,
        )
    return _build_posix_shell_input(
        command_text=command_text,
        working_directory=working_directory,
        shell_executable=shell_executable,
        login=login,
    )
