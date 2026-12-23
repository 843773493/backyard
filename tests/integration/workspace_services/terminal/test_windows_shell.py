"""通过真实 Gateway 和 PTY 验证 Windows 的 Agent Shell。"""

from __future__ import annotations

import sys

import psutil
import pytest

from app.agents.tools.terminal import create_exec_command_tool, create_write_stdin_tool
from tests.support.terminal_runtime.attachment_shell import (
    process_running,
)
from tests.support.terminal_runtime.attachment_shell import (
    shell_model_configuration as shell_model_configuration,  # noqa: PLC0414
)
from tests.support.terminal_runtime.gateway_owner import (
    terminal_runtime as terminal_runtime,  # noqa: PLC0414
)
from tests.support.terminal_runtime.gateway_owner import (
    terminal_workspace_root_path as terminal_workspace_root_path,  # noqa: PLC0414
)
from tests.support.workspace_tool_runtime import WorkspaceToolRuntime


@pytest.mark.skipif(sys.platform != "win32", reason="需要验证原生 Windows ConPTY")
async def test_agent_powershell_starts_directly_and_keeps_interactive_receipt(
    terminal_runtime: WorkspaceToolRuntime,
) -> None:
    container, session_id, context = terminal_runtime
    owner = container.terminal_resource_owner
    execute = create_exec_command_tool(session_id, terminal_owner=owner, invocation_context=context)
    write = create_write_stdin_tool(session_id, terminal_owner=owner, invocation_context=context)
    result = await execute.ainvoke({
        "cmd": (
            '$data = @(\'{"中文":"含引号"}\', "第二项");\n'
            '$data | Select-Object -First 1;\n'
            '$answer = Read-Host "ready-for-input"; Write-Output "answer=$answer"; exit 7'
        ),
        "shell": "powershell.exe",
        "tty": True,
        "yield_time_ms": 3000,
    })
    terminal_id = result["session_id"]
    runtime = await owner._transport.get_resource(terminal_id)
    pid, supervisor = int(runtime["os_pid"]), int(runtime["pty_worker_pid"])
    assert result["shell"] == "powershell.exe"
    assert psutil.Process(pid).name().lower() == "powershell.exe"

    text = [result["output"]]
    if "ready-for-input" not in result["output"]:
        text.append((await write.ainvoke({"session_id": terminal_id}))["output"])
    assert "ready-for-input" in "\n".join(text)
    result = await write.ainvoke({"session_id": terminal_id, "chars": "收到\r", "yield_time_ms": 5000})
    text.append(result["output"])
    transcript = "\n".join(text)
    assert '{"中文":"含引号"}' in transcript
    assert "answer=收到" in transcript
    assert "FromBase64String" not in transcript and "第二项" not in transcript
    assert result["shell"] == "powershell.exe" and result["exit_code"] == 7
    assert "session_id" not in result
    assert (await owner.get_resource(terminal_id))["status"] == "deleted"
    assert not process_running(pid) and not process_running(supervisor)
