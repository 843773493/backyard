from __future__ import annotations

import asyncio
import base64
import errno
import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import ToolMessage

from app.abstractions.terminal.resources import (
    TERMINAL_EXECUTION_CAPACITY_CODE,
    TerminalPluginDisabled,
    TerminalRequestError,
)
from app.agents.custom_tools import CustomToolFactoryContext, build_custom_tools
from app.agents.policy import resolve_agent_custom_tool_specs
from app.agents.tool_invocation_context import (
    ThreadRuntimeBinding,
    ToolInvocationContext,
)
from app.agents.tools import terminal as terminal_module
from app.agents.tools import terminal_command, terminal_contract
from app.agents.tools.extension_invocation import (
    create_extension_catalog_resolver_from_tools,
    create_extension_tool_invoker_tool,
)
from app.agents.tools.terminal import (
    create_exec_command_tool,
    create_write_stdin_tool,
)
from app.agents.tools.terminal_command import _build_terminal_input, windows_shell_argv
from app.agents.tools.terminal_contract import tool_output, truncate_output
from app.core.execution_admission_context import execution_admission_scope
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.execution_pause import ExecutionPause, bind_execution_pause
from app.core.filesystem import native_io_path
from app.core.resource_uri import parse_resource_uri, resource_display_uri
from app.core.session_thread_context import session_thread_owner_scope
from app.core.turn_execution_scope import (
    TurnExecutionScope,
    reset_current_turn_execution_scope,
    set_current_turn_execution_scope,
)
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.gateway.service_plugin import PluginBinding
from app.services.business.terminal_resources.owner import TerminalResourceOwner
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.terminal_plugin_client import TerminalPluginClient
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths
from app.services.mapping.tool_catalog import tools_to_catalog_definitions
from tests.support.resource_owners.sessions import (
    SESSION_A,
    SESSION_B,
    THREAD_A,
    THREAD_B,
    WORKSPACE_ID,
    ResourceOwnerSessionsFake,
)

SOURCE_THREAD_ID = THREAD_A


def _thread_binding(session_id: str = SESSION_A) -> ThreadRuntimeBinding:
    return ThreadRuntimeBinding(session_id=session_id, thread_id=SOURCE_THREAD_ID)


def test_windows_cmd_wrapper_uses_cmd_syntax(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")

    argv = windows_shell_argv(None)
    assert argv == (r"C:\Windows\System32\cmd.exe",)
    terminal_input = _build_terminal_input(
        command_text="echo BACKYARD_CMD_OK",
        shell_executable=argv[0],
        login=True,
        start_marker="__BACKYARD_CMD_START_test__",
        done_marker="__BACKYARD_CMD_DONE_test__",
    )

    assert "${SHELL" not in terminal_input
    assert "printf" not in terminal_input
    assert "echo __BACKYARD_CMD_START_test__" in terminal_input
    assert 'call echo __BACKYARD_CMD_DONE_test__:%%ERRORLEVEL%%' in terminal_input
    assert 'echo __BACKYARD_CMD_DONE_test__:%__BACKYARD_RC%' not in terminal_input
    assert "echo BACKYARD_CMD_OK & call echo" in terminal_input
    assert "\r\ncall echo __BACKYARD_CMD_DONE_test__" not in terminal_input


def test_windows_cmd_interactive_command_has_no_queued_completion_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")

    terminal_input = _build_terminal_input(
        command_text="date\r\n",
        shell_executable="cmd.exe",
        login=True,
        start_marker="__BACKYARD_CMD_START_test__",
        done_marker="__BACKYARD_CMD_DONE_test__",
    )

    assert terminal_input == (
        "echo __BACKYARD_CMD_START_test__\r\n"
        "date & call echo __BACKYARD_CMD_DONE_test__:%%ERRORLEVEL%%\r"
    )


def test_windows_powershell_wrapper_preserves_command_and_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "name", "nt")
    executable = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    argv = windows_shell_argv(executable)
    assert argv == (executable, "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass")
    command = 'Write-Output "中文" | Select-Object -First 1'
    terminal_input = _build_terminal_input(
        command_text=command,
        shell_executable=argv[0],
        login=True,
        start_marker="__BACKYARD_CMD_START_a__",
        done_marker="__BACKYARD_CMD_DONE_a__",
    )

    assert executable not in terminal_input and "-EncodedCommand" not in terminal_input
    assert "FromBase64String" in terminal_input
    assert base64.b64encode(command.encode()).decode() in terminal_input
    assert "Write-Output '__BACKYARD_CMD_START_a__'" in terminal_input
    assert "__BACKYARD_CMD_DONE_a__:" in terminal_input
    assert terminal_input.count("\r") == 1


def test_posix_wrapper_uses_selected_shell_and_keeps_exit_markers() -> None:
    terminal_input = _build_terminal_input(
        command_text="printf hello",
        shell_executable="/bin/sh",
        login=False,
        start_marker="__BACKYARD_CMD_START_a__",
        done_marker="__BACKYARD_CMD_DONE_a__",
    )

    assert "/bin/sh -c 'printf hello'; __backyard_rc=$?" in terminal_input
    assert "__BACKYARD_CMD_START_a__" in terminal_input
    assert "__BACKYARD_CMD_DONE_a__:%s" in terminal_input


def test_terminal_output_marks_port_conflict_as_retryable_environment_issue() -> None:
    result = tool_output(
        terminal_id="terminal_port_conflict",
        terminal={"status": "completed"},
        wall_time_seconds=0.1,
        output="OSError: [Errno 98] Address already in use",
        max_output_tokens=None,
        exit_code=1,
    )

    assert result["exit_code"] == 1
    assert result["status"] == "error"
    assert result["environment_issue"]["code"] == "port_in_use"
    assert result["environment_issue"]["retryable"] is True


def test_explicit_terminal_output_budget_can_preserve_full_output() -> None:
    output = "起始\n" + ("终端输出🙂\n" * 800) + "末尾"
    preview, approximate_tokens = truncate_output(output, None)
    assert len(preview.encode()) <= 8_000 < len(output.encode())
    assert preview.startswith("起始") and preview.endswith("末尾")
    assert "仅显示首尾" in preview
    assert truncate_output(output, approximate_tokens) == (output, approximate_tokens)


class _FakeTerminalClient:
    request_timeout_seconds = 10.0

    def __init__(self, root: Path, *, complete_commands: bool = True) -> None:
        self.root = root
        self.created_cwds: dict[str, str] = {}
        self.terminals: dict[str, dict[str, Any]] = {}
        self.complete_commands = complete_commands
        self.next_id = 1
        self.writes: list[dict[str, str | None]] = []
        self.pending_output: dict[str, str] = {}

    async def create_terminal(
        self,
        *,
        terminal_id: str,
        owner_revision: int,
        title: str,
        agent_id: str | None = None,
        cwd: str | None = None,
        cols: int = 100,
        rows: int = 30,
        shell_argv: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        self.next_id += 1
        terminal = {
            "terminal_id": terminal_id,
            "workspace_id": WORKSPACE_ID,
            "transport_owner_revision": owner_revision,
            "reconciliation_status": "verified",
            "created_at": "2026-10-05T00:00:00Z",
            "updated_at": "2026-10-05T00:00:00Z",
            "title": title,
            "owner_agent_id": agent_id,
            "cwd_relative": os.path.relpath(cwd or str(self.root), self.root),
            "cols": cols,
            "rows": rows,
            "status": "running",
            "last_command_status": None,
            "buffer": "",
        }
        if shell_argv is not None:
            terminal["command"] = shell_argv[0]
            terminal["args"] = list(shell_argv[1:])
        self.terminals[terminal_id] = terminal
        self.created_cwds[terminal_id] = cwd or str(self.root)
        self.pending_output[terminal_id] = ""
        return dict(terminal)

    async def get_resource(self, terminal_id: str) -> dict[str, Any]:
        return dict(self.terminals[terminal_id])

    async def list_resources(self, *, resource_ids: frozenset[str] | None = None) -> list[dict[str, Any]]:
        return [dict(terminal) for rid, terminal in self.terminals.items() if resource_ids is None or rid in resource_ids]

    async def sync_owner_revision(self, terminal_id: str, owner_revision: int, *, for_stop: bool, retained_associations: list[str | None] | None = None) -> None:
        self.terminals[terminal_id]["transport_owner_revision"] = owner_revision

    async def read_terminal(self, terminal_id: str, **kwargs) -> dict[str, Any]:
        output = self.pending_output[terminal_id]
        self.pending_output[terminal_id] = ""
        return {
            "terminal": dict(self.terminals[terminal_id]),
            "output": output,
            "decoder_state": "text",
            "sequence": 1,
            "replay_mode": "incremental",
            "omitted_before_sequence": None,
        }

    async def mark_terminal_backgrounded(self, terminal_id: str, *, source_execution_id: str | None) -> dict[str, Any]:
        terminal = self.terminals[terminal_id]
        terminal["model_backgrounded"] = True
        return dict(terminal)

    async def write_terminal(
        self,
        *,
        terminal_id: str,
        data: str,
        source: str = "agent",
        command: str | None = None,
    ) -> dict[str, Any]:
        self.writes.append(
            {
                "terminal_id": terminal_id,
                "data": data,
                "source": source,
                "command": command,
            }
        )
        terminal = self.terminals[terminal_id]
        if command is None:
            terminal["buffer"] = f"{terminal['buffer']}{data}"
            self.pending_output[terminal_id] += data
            return dict(terminal)
        start_marker = re.search(r"(__BACKYARD_CMD_START_[a-f0-9]+__)", data)
        done_marker = re.search(r"(__BACKYARD_CMD_DONE_[a-f0-9]+__)", data)
        assert start_marker is not None
        assert done_marker is not None
        terminal["last_command"] = command
        terminal["last_command_status"] = "running"
        terminal["last_command_start_marker"] = start_marker.group(1)
        terminal["last_command_done_marker"] = done_marker.group(1)
        terminal["buffer"] = (
            f"{terminal['buffer']}\n{start_marker.group(1)}\n"
            "alpha beta gamma delta epsilon\n"
        )
        if self.complete_commands:
            terminal["buffer"] += f"{done_marker.group(1)}:0\n"
            terminal["last_command_status"] = "completed"
            terminal["last_command_exit_code"] = 0
        self.pending_output[terminal_id] += str(terminal["buffer"])
        return dict(terminal)

    async def stop_resource(
        self,
        terminal_id: str,
        *,
        reason: str | None = None,
    ) -> dict[str, Any]:
        terminal = self.terminals[terminal_id]
        terminal["status"] = "terminated"
        terminal["release_reason"] = reason or "terminal_cancel"
        return {"killed": True, "terminal": dict(terminal)}

    async def delete_resource(self, terminal_id: str) -> dict[str, Any]:
        terminal = self.terminals[terminal_id]
        terminal["status"] = "deleted"
        return {"deleted": True, "terminal": dict(terminal)}


@dataclass
class TerminalEnvironment:
    root: Path
    client: _FakeTerminalClient
    owner: TerminalResourceOwner
    context: ToolInvocationContext


@pytest.fixture
def terminal_env(tmp_path: Path) -> Iterator[TerminalEnvironment]:
    sessions = ResourceOwnerSessionsFake(tmp_path)
    client = _FakeTerminalClient(tmp_path)
    owner = TerminalResourceOwner(
        working_directories=None,
        file_paths=WorkspaceFilePaths(workspace=tmp_path, workspace_id=WORKSPACE_ID, bindings=None),
        sessions=sessions,
        threads=sessions, transport=client, leases=ExternalResourceLeaseLedger(),
        thread_release_fence=sessions.accepts_release,
    )
    context = ToolInvocationContext(thread_binding=_thread_binding())
    admission = ExecutionAdmission(
        session_id=SESSION_A, thread_id=THREAD_A, execution_id="execution-terminal-test",
        job_id="job-terminal-test", admission_idempotency_key="admission-terminal-test",
        execution_origin="internal", turn_id=None,
    )
    tool_token = context.set_tool_call_id("tool-call-terminal-test")
    scope_token = set_current_turn_execution_scope(TurnExecutionScope(admission.execution_id))
    with (
        session_thread_owner_scope(MutationIntentOwner(SESSION_A, THREAD_A), langgraph_thread_id=THREAD_A),
        execution_admission_scope(admission, langgraph_thread_id=THREAD_A),
    ):
        try:
            yield TerminalEnvironment(tmp_path, client, owner, context)
        finally:
            context.reset_tool_call_id(tool_token)
            reset_current_turn_execution_scope(scope_token)


def test_exec_command_schema_advertises_background_lifetime(terminal_env: TerminalEnvironment) -> None:
    tool = create_exec_command_tool(
        session_id=SESSION_A,
        terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )

    schema = tool.args_schema.model_json_schema()

    assert set(schema["properties"]) == {
        "cmd",
        "workdir",
        "tty",
        "yield_time_ms",
        "max_output_tokens",
        "shell",
        "login",
        "retention_scope",
        "lifetime",
    }
    assert schema["required"] == ["cmd"]
    assert schema["properties"]["yield_time_ms"]["default"] == 10_000
    assert schema["properties"]["retention_scope"]["default"] is None
    assert schema["properties"]["retention_scope"]["anyOf"][0]["enum"] == ["thread", "workspace"]
    assert schema["properties"]["lifetime"]["default"] == "managed"
    assert schema["properties"]["lifetime"]["enum"] == ["managed", "independent"]


@pytest.mark.asyncio
async def test_windows_exec_passes_powershell_to_pty_owner_and_reports_shell(
    terminal_env: TerminalEnvironment, monkeypatch: pytest.MonkeyPatch,
) -> None:
    windows = SimpleNamespace(name="nt", environ={"COMSPEC": "cmd.exe"})
    for module in (terminal_module, terminal_command, terminal_contract):
        monkeypatch.setattr(module, "os", windows)
    client = terminal_env.client
    client.complete_commands = False
    context, owner = terminal_env.context, terminal_env.owner
    execute = create_exec_command_tool(SESSION_A, terminal_owner=owner, invocation_context=context)
    continue_execution = create_write_stdin_tool(SESSION_A, terminal_owner=owner, invocation_context=context)

    started = await execute.ainvoke({
        "cmd": 'Read-Host "继续"', "shell": "PowerShell.exe", "yield_time_ms": 1,
    })
    terminal_id = started["session_id"]
    assert started["shell"] == client.terminals[terminal_id]["command"] == "PowerShell.exe"
    assert client.terminals[terminal_id]["args"] == ["-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass"]
    assert client.writes[0]["terminal_id"] == terminal_id
    assert str(client.writes[0]["data"]).startswith("Write-Output '__BACKYARD_CMD_START_")

    continued = await continue_execution.ainvoke({"session_id": terminal_id, "chars": "收到\r"})
    assert continued["session_id"] == terminal_id
    assert continued["shell"] == started["shell"]
    assert client.writes[-1]["data"] == "收到\r"


@pytest.mark.asyncio
async def test_exec_command_creates_independent_terminals_and_applies_options(terminal_env: TerminalEnvironment) -> None:
    client = terminal_env.client
    workspace_root = terminal_env.root
    tool = create_exec_command_tool(
        session_id=SESSION_A,
        terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )

    first = await tool.ainvoke(
        {
            "cmd": "pwd",
            "workdir": "parry_arena",
            "shell": "/bin/sh",
            "login": False,
            "yield_time_ms": 1,
            "max_output_tokens": 2,
        }
    )
    second = await tool.ainvoke({
        "cmd": "printf second",
        "yield_time_ms": 1,
        "retention_scope": "workspace",
    })

    assert first["exit_code"] == 0
    assert "session_id" not in first
    assert first["chunk_id"] != second["chunk_id"]
    assert first["chunk_id"] != first["terminal_id"]
    assert first["original_token_count"] > 2
    assert first["output"] == "alpha be"
    assert client.created_cwds[first["terminal_id"]] == str(
        workspace_root / "parry_arena"
    )
    # 模型可见载荷只承载工作区内相对目录，MUST NOT 出现绝对真实路径（6.3）。
    assert first["cwd_relative"] == "parry_arena"
    assert workspace_root.as_posix() not in json.dumps(first, default=str)
    assert client.terminals[first["terminal_id"]]["status"] == "deleted"
    assert (await terminal_env.owner.get_resource(first["terminal_id"]))["source_thread_id"] == SOURCE_THREAD_ID
    assert (await terminal_env.owner.get_resource(first["terminal_id"]))["retention_scope"] == "thread"
    assert "/bin/sh -c pwd" in str(client.writes[0]["data"])
    assert "cd --" not in str(client.writes[0]["data"])
    assert second["cwd_relative"] == "."
    assert client.created_cwds[second["terminal_id"]] == str(workspace_root)
    assert (await terminal_env.owner.get_resource(second["terminal_id"]))["retention_scope"] == "workspace"


@pytest.mark.asyncio
async def test_exec_command_requires_trusted_thread_binding_before_create(terminal_env: TerminalEnvironment) -> None:
    client = terminal_env.client
    tool = create_exec_command_tool(
        session_id=SESSION_A,
        terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )

    terminal_env.context.thread_binding = None
    with pytest.raises(RuntimeError, match="ThreadRuntimeBinding"):
        await tool.ainvoke({"cmd": "pwd"})

    assert client.next_id == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("workdir", ["parry_arena", "..", ".bkyd", ""])
async def test_exec_command_keeps_shell_native_relative_workdirs(
    terminal_env: TerminalEnvironment, workdir: str,
) -> None:
    execute = create_exec_command_tool(
        SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )
    result = await execute.ainvoke({"cmd": "printf native", "workdir": workdir, "yield_time_ms": 1})
    expected = (terminal_env.root / workdir).resolve()
    assert terminal_env.client.created_cwds[result["terminal_id"]] == str(expected)
    assert result["cwd_relative"] == os.path.relpath(expected, terminal_env.root)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX 原生文件名允许冒号")
@pytest.mark.parametrize("absolute", [False, True])
async def test_exec_command_preserves_uri_like_native_directory_names(
    terminal_env: TerminalEnvironment, absolute: bool,
) -> None:
    workdir = str(terminal_env.root) + "/build://debug" if absolute else "build://debug"
    execute = create_exec_command_tool(
        SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )
    result = await execute.ainvoke({"cmd": "printf native", "workdir": workdir, "yield_time_ms": 1})
    assert terminal_env.client.created_cwds[result["terminal_id"]] == str(terminal_env.root / "build:/debug")
    assert result["cwd_relative"] == "build:/debug"


@pytest.mark.asyncio
@pytest.mark.parametrize("qualified", [False, True])
async def test_exec_command_resolves_directory_uri_in_bound_workspace(
    terminal_env: TerminalEnvironment, qualified: bool,
) -> None:
    gateway_id = "gateway_0123456789abcdef0123456789abcdef"
    token = set_current_gateway_id(gateway_id)
    directory = terminal_env.root / "子目录 with spaces"
    directory.mkdir()
    uri = resource_display_uri(
        scope="workspace", scope_id=WORKSPACE_ID, kind="files",
        tail_segments=("root", directory.name),
        gateway_authority=gateway_id if qualified else None,
    )
    command = "printf backyard://literal-command-text"
    try:
        execute = create_exec_command_tool(
            SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
        )
        result = await execute.ainvoke({"cmd": command, "workdir": uri, "yield_time_ms": 1})
        assert terminal_env.client.created_cwds[result["terminal_id"]] == str(directory)
        assert result["cwd_relative"] == directory.name
        assert str(terminal_env.root) not in json.dumps(result)
        assert terminal_env.client.writes[-1]["command"] == command
        assert command in terminal_env.client.writes[-1]["data"]
    finally:
        reset_current_gateway_id(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["workspace", "gateway", "artifact", "malformed"])
async def test_exec_command_rejects_other_uri_targets_before_creating_pty(
    terminal_env: TerminalEnvironment, target: str,
) -> None:
    local_gateway = "gateway_0123456789abcdef0123456789abcdef"
    token = set_current_gateway_id(local_gateway)
    uri = resource_display_uri(
        scope="workspace",
        scope_id="00000000-0000-4000-8000-000000000002" if target == "workspace" else WORKSPACE_ID,
        kind="files", tail_segments=("root",),
        gateway_authority="gateway_abcdef0123456789abcdef0123456789" if target == "gateway" else None,
    )
    if target == "artifact":
        uri = resource_display_uri(
            scope="workspace", scope_id=WORKSPACE_ID, kind="session",
            tail_segments=(SESSION_A, "attachments", "att_" + "a" * 32),
        )
    elif target == "malformed":
        uri += "/%2Fetc"
    try:
        execute = create_exec_command_tool(
            SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
        )
        with pytest.raises(ValueError):
            await execute.ainvoke({"cmd": "printf SHOULD_NOT_RUN", "workdir": uri})
        assert terminal_env.client.created_cwds == {}
        assert terminal_env.client.writes == []
        assert terminal_env.owner._store.all() == ()
    finally:
        reset_current_gateway_id(token)


@pytest.mark.asyncio
async def test_exec_command_honors_absolute_path_outside_workspace(
    terminal_env: TerminalEnvironment,
) -> None:
    """contract：相对 workdir 锚定 workspace 根；显式绝对路径按原样采用。

    PTY 不提供文件沙箱（cmd 本身即可访问任意路径），因此 workdir 不做
    workspace 边界校验；此处锁定该现状，避免后续把它误当作安全边界。
    """
    external = terminal_env.root.with_name("external-cwd")
    execute = create_exec_command_tool(
        SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )
    result = await execute.ainvoke({"cmd": "printf native", "workdir": str(external), "yield_time_ms": 1})
    assert terminal_env.client.created_cwds[result["terminal_id"]] == str(external)
    assert result["cwd_relative"] == os.path.relpath(external, terminal_env.root)


@pytest.mark.asyncio
async def test_write_stdin_uses_model_session_id_as_terminal_id(terminal_env: TerminalEnvironment) -> None:
    client = terminal_env.client
    existing = await terminal_env.owner.create_terminal(
        session_id=SESSION_A,
        thread_id=SOURCE_THREAD_ID,
        retention_scope="thread",
        title="user terminal",
        holder_id="request:terminal-setup", operation_id="terminal-setup",
    )
    existing["last_command"] = "read value"
    existing["last_command_status"] = "running"
    client.terminals[str(existing["terminal_id"])].update({"last_command": "read value", "last_command_status": "running"})
    tool = create_write_stdin_tool(
        session_id=SESSION_A,
        terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )

    result = await tool.ainvoke(
        {
            "session_id": existing["terminal_id"],
            "chars": "answer\r",
            "yield_time_ms": 1,
        }
    )

    assert result["session_id"] == existing["terminal_id"]
    assert result["terminal_id"] == existing["terminal_id"]
    assert result["chunk_id"] != existing["terminal_id"]
    assert client.writes[-1]["data"] == "answer\r"
    assert client.next_id == 2


@pytest.mark.asyncio
async def test_write_stdin_returns_output_generated_between_tool_calls(
    terminal_env: TerminalEnvironment, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = terminal_env.client
    client.complete_commands = False
    pause = ExecutionPause()
    read_deadlines: list[float] = []
    original_read = client.read_terminal

    async def read_during_wait(terminal_id: str, **kwargs) -> dict[str, Any]:
        deadline = pause.latest_operation_deadline
        assert deadline is not None
        read_deadlines.append(deadline)
        return await original_read(terminal_id, **kwargs)

    monkeypatch.setattr(client, "read_terminal", read_during_wait)
    exec_tool = create_exec_command_tool(
        session_id=SESSION_A,
        terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )
    with bind_execution_pause(pause):
        first = await exec_tool.ainvoke({"cmd": "long task", "yield_time_ms": 1})
    assert first["status"] == "running"
    assert read_deadlines
    assert pause.latest_operation_deadline is None
    terminal_id = first["session_id"]
    terminal = client.terminals[terminal_id]
    done_marker = terminal["last_command_done_marker"]
    client.pending_output[terminal_id] += f"轮间输出😀\r\n{done_marker}:0\r\n"
    terminal["last_command_status"] = "completed"
    terminal["last_command_exit_code"] = 0
    write_tool = create_write_stdin_tool(
        session_id=SESSION_A,
        terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )

    read_deadlines.clear()
    earliest_deadline = pause.clock() + 300
    with bind_execution_pause(pause):
        completed = await write_tool.ainvoke({"session_id": terminal_id, "yield_time_ms": 300_000})

    assert min(read_deadlines) >= earliest_deadline
    assert pause.latest_operation_deadline is None
    assert completed["output"] == "轮间输出😀"
    assert completed["exit_code"] == 0
    assert completed["status"] == "success"
    assert "session_id" not in completed
    assert client.terminals[terminal_id]["status"] == "deleted"


@pytest.mark.parametrize("continuation", [False, True], ids=["exec_command", "write_stdin"])
async def test_terminal_wait_protects_output_read_past_poll_window(
    terminal_env: TerminalEnvironment, monkeypatch: pytest.MonkeyPatch, continuation: bool,
) -> None:
    client = terminal_env.client
    client.complete_commands = False
    execute = create_exec_command_tool(
        SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )
    if continuation:
        running = await execute.ainvoke({"cmd": "read value", "yield_time_ms": 1})
        tool = create_write_stdin_tool(
            SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
        )
        arguments = {"session_id": running["session_id"], "chars": "answer\r", "yield_time_ms": 1}
    else:
        tool = execute
        arguments = {"cmd": "long task", "yield_time_ms": 1}

    pause = ExecutionPause()
    final_read_started = asyncio.Event()
    deliver_output = asyncio.Event()
    original_read = client.read_terminal
    reads = 0

    async def read(terminal_id: str, **kwargs) -> dict[str, Any]:
        nonlocal reads
        reads += 1
        if reads == 2:
            client.pending_output[terminal_id] = "最后一次读取的输出\n"
            result = await original_read(terminal_id, **kwargs)
            final_read_started.set()
            await deliver_output.wait()
            return result
        return await original_read(terminal_id, **kwargs)

    monkeypatch.setattr(client, "read_terminal", read)
    started = pause.clock()
    with bind_execution_pause(pause):
        task = asyncio.create_task(tool.ainvoke(arguments))
    try:
        async with asyncio.timeout(5):
            await final_read_started.wait()
            assert pause.clock() >= started + 0.25
            deadline = pause.latest_operation_deadline
            assert deadline is not None and deadline > pause.clock() + 1
            deliver_output.set()
            result = await task
        assert "最后一次读取的输出" in result["output"]
        assert reads == 2
        assert pause.latest_operation_deadline is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_exec_command_returns_failure_when_pty_exits_without_command_result(
    terminal_env: TerminalEnvironment, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = terminal_env.client
    client.complete_commands = False
    original_read = client.read_terminal

    async def exit_then_read(terminal_id: str, **kwargs) -> dict[str, Any]:
        client.terminals[terminal_id].update(status="exited", last_command_status="exited", release_reason="pty_exit")
        client.pending_output[terminal_id] += "shell disconnected"
        return await original_read(terminal_id, **kwargs)

    monkeypatch.setattr(client, "read_terminal", exit_then_read)
    execute = create_exec_command_tool(
        SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )
    result = await execute.ainvoke({"cmd": "long task", "yield_time_ms": 1})

    assert result["status"] == "error"
    assert result["terminal_status"] == "exited"
    assert result["release_reason"] == "pty_exit"
    assert "未取得命令退出码" in result["error"]
    assert "shell disconnected" in result["output"]
    assert "session_id" not in result and "exit_code" not in result
    assert not client.terminals[result["terminal_id"]].get("model_backgrounded")


@pytest.mark.asyncio
async def test_write_stdin_reads_interactive_output_then_preserves_unread_exit_diagnostics(
    terminal_env: TerminalEnvironment,
) -> None:
    client = terminal_env.client
    terminal = await terminal_env.owner.create_terminal(
        session_id=SESSION_A, thread_id=SOURCE_THREAD_ID, retention_scope="thread",
        title="interactive", holder_id="request:terminal-setup", operation_id="terminal-setup",
    )
    rid = str(terminal["terminal_id"])
    write = create_write_stdin_tool(
        SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )
    client.pending_output[rid] = "previous output\n"
    interactive = await write.ainvoke({"session_id": rid, "chars": "hello\r", "yield_time_ms": 1})
    assert interactive["output"] == "previous output\nhello"
    assert interactive["status"] == "interactive"
    assert interactive["session_id"] == rid
    assert "exit_code" not in interactive

    client.terminals[rid].update(status="exited", release_reason="pty_exit")
    client.pending_output[rid] = "final shell diagnostics"
    exited = await write.ainvoke({"session_id": rid})
    assert exited["status"] == "error"
    assert exited["terminal_status"] == "exited"
    assert exited["output"] == "final shell diagnostics"
    assert "session_id" not in exited and "exit_code" not in exited
    assert len(client.writes) == 1


def test_write_stdin_schema_uses_trained_session_id_parameter(terminal_env: TerminalEnvironment) -> None:
    tool = create_write_stdin_tool(
        session_id=SESSION_A,
        terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )

    schema = tool.args_schema.model_json_schema()

    assert set(schema["properties"]) == {
        "session_id",
        "chars",
        "keep_in_workspace",
        "yield_time_ms",
        "max_output_tokens",
    }
    assert schema["required"] == ["session_id"]


@pytest.mark.asyncio
async def test_terminal_extension_tools_are_scoped_to_owner_session(
    terminal_env: TerminalEnvironment, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owned = await terminal_env.owner.create_terminal(
        session_id=SESSION_A,
        thread_id=SOURCE_THREAD_ID,
        retention_scope="thread",
        title="owned",
        holder_id="request:terminal-setup", operation_id="terminal-setup",
    )
    await terminal_env.owner.create_terminal(
        session_id=SESSION_B,
        thread_id=THREAD_B,
        retention_scope="thread",
        title="foreign",
        holder_id="request:terminal-setup", operation_id="terminal-setup",
    )
    factory_context = CustomToolFactoryContext(
        agent_id="default", sender_agent_id="default", workspace_root=terminal_env.root,
        background_task_registry=MagicMock(), background_message_bus=MagicMock(),
        job_event_bus=MagicMock(), job_service=None, session_context_query_service=MagicMock(),
        workspace_session_context_client=MagicMock(),
        config_service=MagicMock(), browser_resource_owner=MagicMock(),
        terminal_resource_owner=terminal_env.owner,
        invocation_context=terminal_env.context,
    )
    specs = tuple(
        spec for spec in resolve_agent_custom_tool_specs([])
        if spec.name in {"list_terminal_sessions", "kill_terminal"}
    )
    tools = build_custom_tools(specs, context=factory_context)
    definitions = tools_to_catalog_definitions([
        create_exec_command_tool(
            SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
        ),
        create_write_stdin_tool(
            SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
        ),
        *tools,
    ], custom_specs=specs)
    assert {item["id"]: item["group_id"] for item in definitions} == {
        "exec_command": "default", "write_stdin": "default",
        "list_terminal_sessions": "extension:terminal", "kill_terminal": "extension:terminal",
    }
    assert {item["id"]: (item["origin"], item["kind"]) for item in definitions} == {
        "exec_command": ("builtin", "default"), "write_stdin": ("builtin", "default"),
        "list_terminal_sessions": ("custom", "extension"), "kill_terminal": ("custom", "extension"),
    }
    invoker = create_extension_tool_invoker_tool(
        tools,
        catalog_binding_resolver=create_extension_catalog_resolver_from_tools(tools),
        invocation_context=terminal_env.context,
    )
    call_id = terminal_env.context.require_tool_call_id()

    async def call(tool_name: str, arguments: dict[str, object]) -> dict[str, Any]:
        result = await invoker.ainvoke({
            "name": invoker.name, "id": call_id, "type": "tool_call",
            "args": {"tool_name": tool_name, "arguments": arguments},
        })
        assert isinstance(result, ToolMessage)
        assert result.tool_call_id == call_id
        assert result.name == invoker.name
        assert result.status == "success"
        return json.loads(result.content)

    client = terminal_env.client
    rid = str(owned["terminal_id"])
    long_command = "printf " + "x" * 30_000
    client.terminals[rid].update(last_command=long_command, last_command_status="running")
    mark = "__BACKYARD_CMD_DONE_abc__"
    client.terminals[rid]["last_command_done_marker"] = mark
    client.pending_output[rid] = f"last line\n{mark}:0\n"
    listed = await call("list_terminal_sessions", {})
    killed = await call("kill_terminal", {"session_id": rid})
    assert [item["session_id"] for item in listed["sessions"]] == [
        owned["terminal_id"]
    ]
    assert killed["status"] == "terminated"
    assert killed["release_reason"] == "model_requested"
    assert killed["output"] == "last line"
    assert listed["sessions"][0]["command"] == long_command[:319] + "…"
    assert parse_resource_uri(listed["sessions"][0]["workdir_uri"]).tail_segments == ("root",)
    assert client.terminals[rid]["last_command"] == long_command
    client.terminals[rid].update(status="exited", release_reason=None)
    already_exited = await call("kill_terminal", {"session_id": rid})
    assert already_exited["status"] == "exited"
    assert already_exited["release_reason"] is None
    assert already_exited["output"] == ""
    client.terminals[rid]["status"] = "running"
    stop = client.stop_resource

    async def lose_receipt(terminal_id: str, *, reason: str | None = None) -> None:
        await stop(terminal_id, reason=reason)
        raise ConnectionError("丢弃原停止回执")

    stop_once = AsyncMock(side_effect=lose_receipt)
    monkeypatch.setattr(client, "stop_resource", stop_once)
    kill = next(tool for tool in tools if tool.name == "kill_terminal")
    failed = await kill.ainvoke({
        "name": kill.name, "id": call_id, "type": "tool_call", "args": {"session_id": rid},
    })
    assert isinstance(failed, ToolMessage) and failed.status == "error"
    receipt = json.loads(failed.content)
    assert (receipt["stage"], receipt["outcome"], receipt["terminal_id"]) == ("stop", "unknown", rid)
    assert client.terminals[rid]["status"] == "terminated"
    stop_once.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["disabled", "create", "capacity", "disabled_before_write", "write"])
async def test_exec_command_pairs_terminal_service_failure_by_dispatch_stage(
    terminal_env: TerminalEnvironment, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    write_error = TerminalPluginDisabled() if stage == "disabled_before_write" else ConnectionError("终端连接中断")
    write = AsyncMock(side_effect=write_error)
    monkeypatch.setattr(terminal_env.client, "write_terminal", write)
    if stage == "disabled":
        transport = TerminalPluginClient(
            workspace_id=WORKSPACE_ID, gateway_url="http://terminal.test",
            binding=PluginBinding(
                workspace_id=WORKSPACE_ID, package_id="backyard.developer-tools",
                package_version="0.1.1", plugin_id="terminal", enabled=False,
            ),
        )
        monkeypatch.setattr(terminal_env.client, "create_terminal", transport.create_terminal)
    elif stage == "create":
        monkeypatch.setattr(terminal_env.client, "create_terminal", AsyncMock(side_effect=TerminalRequestError(
            method="POST", path="/api/terminals", status=409, response_body="",
        )))
    elif stage == "capacity":
        async def reject(*, terminal_id: str, owner_revision: int, **_: object) -> None:
            error = TerminalRequestError(method="POST", path="/api/terminals", status=409,
                                         response_body="", capacity_limit=64)
            error.creation_receipt = {"resource_id": terminal_id, "workspace_id": WORKSPACE_ID,
                                      "owner_revision": owner_revision, "outcome": "not_created"}
            raise error
        monkeypatch.setattr(terminal_env.client, "create_terminal", reject)
    terminal_tool = create_exec_command_tool(
        session_id=SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )
    call_id = terminal_env.context.require_tool_call_id()

    result = await terminal_tool.ainvoke({
        "name": terminal_tool.name, "id": call_id, "type": "tool_call", "args": {"cmd": "echo ready"},
    })

    assert isinstance(result, ToolMessage)
    assert result.tool_call_id == call_id
    assert result.status == "error"
    record, = terminal_env.owner._store.all()
    leases = terminal_env.owner._leases.leases_for_resource(record.resource_id)
    if stage in {"disabled", "capacity"}:
        assert (record.status, record.reconciliation_status) == ("deleted", "verified")
        assert record.thread_associations == []
        assert not leases
    elif stage == "disabled_before_write":
        assert (record.status, record.reconciliation_status) == ("running", "verified")
        assert not leases
    else:
        assert record.reconciliation_status == "unknown"
        assert [lease.status for lease in leases] == ["reconcile_required"]
    receipt = json.loads(result.content)
    if stage == "write":
        write.assert_awaited_once()
        assert (receipt["stage"], receipt["submission"], receipt["terminal_id"]) == ("write", "unknown", record.resource_id)
        assert "勿重复发送" in receipt["error"]
    elif stage == "disabled_before_write":
        write.assert_awaited_once()
        assert (receipt["stage"], receipt["submission"], receipt["terminal_id"]) == ("write", "not_dispatched", record.resource_id)
        assert "启用终端插件" in result.content
    else:
        write.assert_not_awaited()
        assert (receipt["stage"], receipt["submission"]) == ("create", "not_dispatched")
        if stage == "disabled":
            assert "启用终端插件" in receipt["error"]
        elif stage == "capacity":
            assert receipt["code"] == TERMINAL_EXECUTION_CAPACITY_CODE
            assert receipt["limit"] == 64 and receipt["creation_outcome"] == "not_created"
        else:
            assert receipt["creation_outcome"] == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize(("winerror", "blocked", "lifetime"), [
    (5, False, "managed"),
    (32, False, "managed"),
    (5, True, "managed"),
    (32, True, "independent"),
])
async def test_exec_command_retries_only_windows_receipt_publication(
    terminal_env: TerminalEnvironment, monkeypatch: pytest.MonkeyPatch,
    winerror: int, blocked: bool, lifetime: str,
) -> None:
    owner, client, context = terminal_env.owner, terminal_env.client, terminal_env.context
    tool = create_exec_command_tool(SESSION_A, terminal_owner=owner, invocation_context=context)
    record_path = native_io_path(owner._store.path)
    candidates: list[Path] = []
    receipt_published = False
    create = client.create_terminal
    independent_commands: list[object] = []
    replace = Path.replace

    async def create_once(*, independent: object = None, **arguments: Any) -> dict[str, Any]:
        if independent is not None:
            independent_commands.append(independent)
        return await create(**arguments)

    def replace_receipt(source: Path, target: Path) -> Path:
        nonlocal receipt_published
        if (target == record_path and not receipt_published
                and json.loads(source.read_bytes())["records"][0]["status"] == "running"):
            candidates.append(source)
            if len(candidates) == 1 or blocked:
                error = PermissionError(errno.EACCES, "终端记录替换被拒绝", str(target))
                error.winerror = winerror
                raise error
            receipt_published = True
        return replace(source, target)

    call_id = context.require_tool_call_id()
    with monkeypatch.context() as fault:
        fault.setattr(client, "create_terminal", create_once)
        fault.setattr(Path, "replace", replace_receipt)
        result = await tool.ainvoke({
            "name": tool.name, "type": "tool_call", "id": call_id,
            "args": {"cmd": "echo ready", "yield_time_ms": 1, "lifetime": lifetime},
        })

    assert isinstance(result, ToolMessage) and result.tool_call_id == call_id
    assert len(client.terminals) == 1 and client.next_id == 2
    assert len(candidates) == (4 if blocked else 2) and len(set(candidates)) == 1
    assert not candidates[0].exists()
    assert len(independent_commands) == (1 if lifetime == "independent" else 0)
    if not blocked:
        assert result.status == "success" and len(client.writes) == 1
        return

    assert result.status == "error" and not client.writes
    receipt = json.loads(result.content)
    assert receipt["creation_outcome"] == "unknown"
    if lifetime == "independent":
        assert (receipt["submission"], receipt["operation_id"]) == ("unknown", call_id)
        assert "勿重复派发" in receipt["error"]
    else:
        assert receipt["submission"] == "not_dispatched" and "命令未提交" in receipt["error"]
    record, = owner._store.all()
    persisted, = json.loads(record_path.read_bytes())["records"]
    assert record.reconciliation_status == persisted["reconciliation_status"] == "unknown"
    lease, = owner._leases.leases_for_resource(record.resource_id)
    assert (lease.status, lease.operation_id) == ("reconcile_required", call_id)


@pytest.mark.asyncio
async def test_write_stdin_with_disabled_plugin_preserves_original_terminal(
    terminal_env: TerminalEnvironment, monkeypatch: pytest.MonkeyPatch,
) -> None:
    terminal = await terminal_env.owner.create_terminal(
        session_id=SESSION_A, thread_id=SOURCE_THREAD_ID, retention_scope="thread",
        title="original terminal", holder_id="request:terminal-setup", operation_id="terminal-setup",
    )
    terminal_id = str(terminal["terminal_id"])
    original = terminal_env.owner._store.get(terminal_id)
    monkeypatch.setattr(
        terminal_env.client, "get_resource", AsyncMock(side_effect=TerminalPluginDisabled()),
    )
    tool = create_write_stdin_tool(
        session_id=SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )
    result = await tool.ainvoke({
        "name": tool.name, "id": terminal_env.context.require_tool_call_id(), "type": "tool_call",
        "args": {"session_id": terminal_id, "chars": "test"},
    })

    assert isinstance(result, ToolMessage)
    assert result.status == "error"
    assert terminal_env.owner._store.get(terminal_id) == original
    assert not terminal_env.owner._leases.leases_for_resource(terminal_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["exec_command", "write_stdin", "read_only"])
async def test_read_failure_does_not_hide_confirmed_input(
    terminal_env: TerminalEnvironment, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    if action == "exec_command":
        tool = create_exec_command_tool(
            SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
        )
        args = {"cmd": "printf test"}
    else:
        terminal = await terminal_env.owner.create_terminal(
            session_id=SESSION_A, thread_id=SOURCE_THREAD_ID, retention_scope="thread",
            title="original terminal", holder_id="request:terminal-setup", operation_id="terminal-setup",
        )
        tool = create_write_stdin_tool(
            SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
        )
        args = {"session_id": terminal["terminal_id"], "chars": "test" if action == "write_stdin" else ""}
    monkeypatch.setattr(terminal_env.client, "read_terminal", AsyncMock(side_effect=ConnectionError("输出响应丢失")))
    result = await tool.ainvoke({
        "name": tool.name, "id": terminal_env.context.require_tool_call_id(), "type": "tool_call", "args": args,
    })
    assert isinstance(result, ToolMessage) and result.status == "error"
    record, = terminal_env.owner._store.all()
    receipt = json.loads(result.content)
    assert receipt["stage"] == "read" and receipt["terminal_id"] == record.resource_id
    assert receipt["submission"] == ("not_requested" if action == "read_only" else "accepted")
    assert len(terminal_env.client.writes) == (0 if action == "read_only" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("completed", [False, True])
async def test_exec_retains_known_command_facts_when_terminal_settlement_fails(
    terminal_env: TerminalEnvironment, monkeypatch: pytest.MonkeyPatch, completed: bool,
) -> None:
    terminal_env.client.complete_commands = completed
    method = "delete_resource" if completed else "mark_terminal_backgrounded"
    failed_settlement = AsyncMock(side_effect=ConnectionError("收尾响应丢失"))
    monkeypatch.setattr(terminal_env.client, method, failed_settlement)
    tool = create_exec_command_tool(
        SESSION_A, terminal_owner=terminal_env.owner, invocation_context=terminal_env.context,
    )
    result = await tool.ainvoke({
        "name": tool.name, "id": terminal_env.context.require_tool_call_id(), "type": "tool_call",
        "args": {"cmd": "printf test", "yield_time_ms": 0},
    })
    assert isinstance(result, ToolMessage) and result.status == "error"
    receipt = json.loads(result.content)
    record, = terminal_env.owner._store.all()
    assert receipt["terminal_id"] == record.resource_id
    assert receipt["submission"] == "accepted"
    assert receipt["stage"] == ("complete" if completed else "background")
    assert "alpha beta gamma delta epsilon" in receipt["output"]
    if completed:
        assert receipt["exit_code"] == 0 and "不要重发命令" in receipt["error"]
    else:
        assert receipt["session_id"] == record.resource_id
        assert "exit_code" not in receipt
    failed_settlement.assert_awaited_once()
    assert len(terminal_env.client.writes) == 1
