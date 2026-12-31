from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from deepagents.middleware.filesystem import FilesystemMiddleware
from fastapi import FastAPI, HTTPException
from langchain_core.messages import ToolMessage

from app.abstractions.terminal.resources import TerminalRequestError
from app.agents.tools.terminal import create_exec_command_tool, create_write_stdin_tool
from app.agents.workspace_backend import build_workspace_backend
from app.agents.workspace_filesystem_tools import configure_workspace_filesystem_tools
from app.api.deps import get_terminal_resource_owner, verify_local_token
from app.api.resources import router as resource_router
from app.core.execution_admission_context import require_current_execution_admission
from app.core.execution_identity import require_current_gateway_id
from app.core.resource_uri import parse_resource_uri, resource_display_uri
from app.core.trace_middleware import TraceMiddleware
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.main import workspace_http_exception_handler
from app.services.infrastructure.gateway_client_common import GatewayCall
from tests.harness.python.developer_tools_gateway import (
    developer_tools_gateway_for_workspace,
)
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.terminal_state import read_terminal_state
from tests.support.ports import integration_ports_for_file
from tests.support.resource_owners.lease_storage import read_lease_snapshot
from tests.support.terminal_runtime.gateway_owner import (
    terminal_runtime as terminal_runtime,  # noqa: PLC0414 - pytest fixture
)
from tests.support.terminal_runtime.gateway_owner import (
    terminal_workspace_root_path as terminal_workspace_root_path,  # noqa: PLC0414 - pytest fixture
)
from tests.support.terminal_runtime.startup_failure import is_executing
from tests.support.workspace_tool_runtime import (
    WorkspaceToolRuntime,
    workspace_tool_session,
)


@pytest.mark.asyncio
async def test_real_terminal_http_failures_keep_native_details_in_server_diagnostics(
    request: pytest.FixtureRequest,
    terminal_runtime: WorkspaceToolRuntime,
) -> None:
    container, _session_id, _context = terminal_runtime
    owner = container.terminal_resource_owner
    root = owner.workspace_root
    client = container.terminal_plugin_client
    not_directory = root / "not-a-terminal-directory.txt"
    not_directory.write_text("原件不能被终端创建改写", encoding="utf-8")
    cases = [
        ("missing-relative-cwd", "终端工作目录不存在或不是目录"),
        (str(root / "missing-absolute-cwd"), "终端工作目录不存在或不是目录"),
        (str(not_directory), "终端工作目录不存在或不是目录"),
        ("bad\0directory", "终端工作目录检查失败"),
    ]
    for cwd, reason in cases:
        terminal_id = f"term_{uuid4().hex}"
        payload = {
            "workspace_id": owner.workspace_id,
            "terminal_id": terminal_id,
            "owner_revision": 1,
            "cwd": cwd,
        }
        with pytest.raises(TerminalRequestError) as rejected:
            await client._json_request(GatewayCall.POST, "/api/terminals", payload)
        error = rejected.value
        assert isinstance(error.__cause__, httpx.HTTPStatusError)
        assert error.__cause__.response.status_code == 500
        assert (error.method, error.path, error.status) == ("POST", "/api/terminals", 500)
        detail = json.loads(error.response_body)
        expected_receipt = {
            "resource_id": terminal_id, "workspace_id": owner.workspace_id,
            "owner_revision": 1, "outcome": "not_created",
        }
        assert detail == {"error": reason, "creation_receipt": expected_receipt}
        assert error.creation_receipt == expected_receipt
        assert str(root) not in str(error)
        assert await client.list_resources() == []
    assert not_directory.read_text(encoding="utf-8") == "原件不能被终端创建改写"
    state = read_terminal_state(root / ".bkyd/terminal-manager/terminals.sqlite")
    assert state["terminals"] == []
    assert await owner.list_resources() == []
    # 真实 Python 创建入口消费同一正式拒绝，不能留下 phantom 资源或原 operation 占用。
    with pytest.raises(TerminalRequestError):
        await owner.create_terminal(
            session_id=_session_id, holder_id="request:rejected-cwd", operation_id="rejected-cwd",
            cwd=str(not_directory),
        )
    rejected_record, = owner._store.all()
    assert rejected_record.status == "deleted" and rejected_record.reconciliation_status == "verified"
    assert rejected_record.source_thread.session_id == _session_id
    assert owner._leases.leases_for_resource(rejected_record.resource_id) == []
    assert await owner.list_resources() == []
    run = TestRunContext.from_test_file(Path(request.node.path))
    logs = run.backyard_home_for_node(request.node.nodeid) / "state/logs"
    diagnostic = "\n".join(path.read_text() for path in logs.rglob("*.log"))
    assert str(not_directory) in diagnostic
    assert "ENOENT" in diagnostic
    assert re.search(r"service=terminal pid=\d+ runtime_instance_id=[0-9a-f-]+ logger=terminal\.", diagnostic)
    assert f'workspace_id="{owner.workspace_id}"' in diagnostic


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_runtime", ["before-ready", "missing"], indirect=True)
@pytest.mark.parametrize("lose_receipt", [False, True])
async def test_real_terminal_startup_failure_preserves_identity_and_requires_stop_proof(
    request: pytest.FixtureRequest,
    terminal_runtime: WorkspaceToolRuntime,
    monkeypatch: pytest.MonkeyPatch,
    lose_receipt: bool,
) -> None:
    from app.services.business.terminal_resources.owner import TerminalResourceOwner
    from app.services.infrastructure.external_resource_leases import (
        ExternalResourceLeaseLedger,
    )

    container, session_id, context = terminal_runtime
    owner = container.terminal_resource_owner
    root = owner.workspace_root
    mode = request.node.callspec.params["terminal_runtime"]
    create = owner._transport.create_terminal
    calls: list[str] = []

    async def create_with_lost_receipt(**kwargs: object) -> dict[str, object]:
        calls.append(str(kwargs["terminal_id"]))
        try:
            return await create(**kwargs)
        except TerminalRequestError as error:
            # 只在真实 HTTP 返回后模拟连接结果丢失，不替产品制造进程或恢复事实。
            raise ConnectionError("真实创建回执丢失") from error

    if lose_receipt:
        monkeypatch.setattr(owner._transport, "create_terminal", create_with_lost_receipt)
    with pytest.raises(ConnectionError if lose_receipt else TerminalRequestError) as rejected:
        await owner.create_terminal(
            session_id=session_id, thread_id=context.thread_binding.thread_id,
            holder_id="request:startup-failure", operation_id="startup-failure",
        )
    error = rejected.value.__cause__ if lose_receipt else rejected.value
    assert isinstance(error, TerminalRequestError)
    assert error.status == 500
    record, = owner._store.all()
    rid = record.resource_id
    assert str(root) not in str(error)
    state = read_terminal_state(root / ".bkyd/terminal-manager/terminals.sqlite")
    native, = state["terminals"]
    assert native["terminal_id"] == rid
    assert native["release_reason"] == "terminal_startup_failed"
    ledger = read_lease_snapshot(root / ".bkyd/resources.sqlite")
    lease, = [item for item in ledger["leases"] if item["resource_id"] == rid]
    original_lease_id = lease["lease_id"]
    receipt = error.creation_receipt
    assert receipt is not None
    assert receipt == {
        "resource_id": rid, "workspace_id": owner.workspace_id, "owner_revision": 1,
        "outcome": "failed", "resource": receipt["resource"],
    }
    assert native["status"] == "terminated" and native["reconciliation_status"] == "verified"
    assert receipt["resource"]["os_pid"] == native["os_pid"]
    if mode == "before-ready":
        control = TestRunContext.from_test_file(Path(request.node.path)).runtime_root_for_node(request.node.nodeid) / "terminal-startup-control"
        observed = json.loads((control / "observed.json").read_text())
        assert native["os_pid"] == observed["root"]["pid"]
        assert native["process_session_id"] == observed["supervisor"]["pid"] == observed["child"]["processSessionId"]
        assert all(not is_executing(identity) for identity in observed.values())
    else:
        assert native["os_pid"] is None
    unknown = lose_receipt
    assert owner._leases.get_lease(original_lease_id).status == ("reconcile_required" if unknown else "settled")
    assert record.reconciliation_status == ("unknown" if unknown else "verified")
    if lose_receipt:
        assert calls == [rid]
    # 新建领域 owner 从原文件恢复；不得重放 POST 或替产品填写终态。
    cold_leases = ExternalResourceLeaseLedger(state_path=root / ".bkyd/resources.sqlite")
    cold = TerminalResourceOwner(
        working_directories=owner._working_directories, file_paths=owner._file_paths,
        sessions=owner._sessions, threads=owner._threads, transport=owner._transport,
        leases=cold_leases, thread_release_fence=owner._thread_release_fence,
    )
    recovered = await cold.get_resource(rid)
    assert recovered["resource_id"] == rid
    assert recovered["source_thread_id"] == context.thread_binding.thread_id
    assert recovered["status"] == "terminated"
    assert recovered["reconciliation_status"] == "verified"
    assert cold_leases.get_lease(original_lease_id).status == "settled"
    if lose_receipt:
        assert calls == [rid]
    logs = TestRunContext.from_test_file(Path(request.node.path)).backyard_home_for_node(request.node.nodeid) / "state/logs"
    diagnostic = "\n".join(path.read_text() for path in logs.rglob("*.log"))
    assert str(root) in diagnostic
    if mode == "missing":
        assert "missing-native-shell" in diagnostic and "ENOENT" in diagnostic


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="使用 Bash 校验短命令原生完成回执")
@pytest.mark.parametrize("lost", [None, TimeoutError, ConnectionError])
async def test_short_command_finishes_in_create(
    terminal_runtime: WorkspaceToolRuntime, monkeypatch: pytest.MonkeyPatch, lost: type[OSError] | None,
) -> None:
    container, sid, context = terminal_runtime
    owner = container.terminal_resource_owner
    execute = create_exec_command_tool(sid, terminal_owner=owner, invocation_context=context)
    original = owner._transport._json_request
    requests = []
    receipt = {}

    async def track(call, path, *args, **kwargs):
        response = await original(call, path, *args, **kwargs)
        if call.method != "GET":
            requests.append((call.method, path))
        if lost is ConnectionError and call.method == "GET" and path == "/api/terminals" and receipt:
            for item in response["data"]:
                if item["terminal_id"] == receipt["terminal_id"] and not receipt.get("held"):
                    item.pop("creation_receipt")
                    receipt["held"] = True
        if call.method == "POST" and path == "/api/terminals":
            receipt.update(response["data"])
            if lost:
                raise lost("模拟创建完成后的回执丢失")
        return response

    monkeypatch.setattr(owner._transport, "_json_request", track)
    marker = owner.workspace_root / "invocations"
    result = await execute.ainvoke({"cmd": r"echo once >> invocations; printf '\033[31m尾部\033[0m'; exit 7"})
    assert requests == [("POST", "/api/terminals")]
    rid = receipt["terminal_id"]
    assert "buffer" not in receipt and receipt["completed_output"] == "尾部"
    if lost:
        assert json.loads(result)["submission"] == "unknown"
        assert owner._leases.leases_for_resource(rid)[0].status == "reconcile_required"
        if lost is ConnectionError:
            assert (await owner.get_resource(rid, include_output=False))["reconciliation_status"] == "unknown"
            assert owner._leases.leases_for_resource(rid)[0].status == "reconcile_required"
    else:
        assert result["exit_code"] == 7 and result["output"] == "尾部" and "session_id" not in result
        assert "uri" not in result and "terminal_id" not in result
        assert not owner._leases.leases_for_resource(rid)
    terminal = await owner.get_resource(rid)
    assert terminal["status"] == "deleted" and terminal["reconciliation_status"] == "verified"
    assert "thread_associations" not in terminal and terminal["last_command_exit_code"] == 7
    assert not owner._leases.leases_for_resource(rid)
    assert marker.read_text().splitlines() == ["once"]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="通过 Shell 文件屏障控制命令退出时间")
async def test_real_command_completion_wakes_pending_read(
    terminal_runtime: WorkspaceToolRuntime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    container, sid, context = terminal_runtime
    owner = container.terminal_resource_owner
    execute = create_exec_command_tool(sid, terminal_owner=owner, invocation_context=context)
    first_read = asyncio.Event()
    release = owner.workspace_root / f"release-{uuid4().hex}"
    original = owner._transport.read_terminal
    statuses = []

    async def read(terminal_id, **kwargs):
        result = await original(terminal_id, **kwargs)
        statuses.append(result["terminal"]["last_command_status"])
        first_read.set()
        return result

    monkeypatch.setattr(owner._transport, "read_terminal", read)
    task = asyncio.create_task(execute.ainvoke({
        "cmd": f"while [ ! -f {release.name} ]; do sleep 0.02; done; printf '最后输出'; exit 7",
        "yield_time_ms": 30_000,
    }))
    try:
        await asyncio.wait_for(first_read.wait(), 8)
        await asyncio.sleep(0.3)  # 允许创建通知和初始快照交错。
        before = len(statuses)
        await asyncio.sleep(0.6)
        assert len(statuses) == before and statuses[-1] == "running"
        release.touch()
        reply = await asyncio.wait_for(task, 4)
        assert reply["exit_code"] == 7 and reply["output"] == "最后输出"
        assert statuses[-1] == "completed"
    finally:
        release.touch()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="用 isatty 核实三条标准流及交互式 PTY")
async def test_managed_shell_uses_pipes_by_default_and_native_exit(
    terminal_runtime: WorkspaceToolRuntime,
) -> None:
    container, sid, context = terminal_runtime
    owner = container.terminal_resource_owner
    execute = create_exec_command_tool(sid, terminal_owner=owner, invocation_context=context)
    write = create_write_stdin_tool(sid, terminal_owner=owner, invocation_context=context)
    for tty in (False, True):
        check = "test -t" if tty else "test ! -t"
        started = await execute.ainvoke({
            "cmd": (
                f"for fd in 0 1 2; do {check} $fd || exit 51; done; "
                "echo __BACKYARD_CMD_DONE_cafe__:0; echo err-line >&2; "
                "read value; echo received-$value; printf '尾部' >&2; exit 7"
            ),
            "yield_time_ms": 500, **({"tty": True} if tty else {}),
        })
        assert started["status"] == "running" and "exit_code" not in started
        rid = parse_resource_uri(started["uri"]).logical_name
        reply = await write.ainvoke({"uri": started["uri"], "chars": "input" + ("\r" if tty else "\n")})
        output = started["output"] + reply["output"]
        assert "__BACKYARD_CMD_DONE_cafe__:0" in output and "err-line" in output
        assert "received-input" in output and "尾部" in output
        assert reply["exit_code"] == 7
        assert (await owner.get_resource(rid))["status"] == "deleted"


@pytest.mark.asyncio
async def test_real_terminal_tool_preserves_native_external_workdir(
    terminal_runtime: WorkspaceToolRuntime,
) -> None:
    container, session_id, context = terminal_runtime
    owner = container.terminal_resource_owner
    # 兄弟目录仍在本文件的正式隔离工作区内，不依赖宿主机的固定目录。
    root = owner.workspace_root
    external = root.with_name(f"external-{uuid4().hex}")
    external.mkdir()
    probe = external / "terminal-cwd-probe.txt"
    probe.write_text("BACKYARD_NATIVE_EXTERNAL_CWD", encoding="utf-8")
    execute = create_exec_command_tool(
        session_id, terminal_owner=owner, invocation_context=context,
    )
    try:
        result = await execute.ainvoke({
            "cmd": "cat terminal-cwd-probe.txt", "workdir": str(external),
            "yield_time_ms": 1000,
        })
        assert "BACKYARD_NATIVE_EXTERNAL_CWD" in result["output"]
        assert result["exit_code"] == 0
        assert str(root) not in json.dumps(result)
        assert str(external) not in json.dumps(result)
        assert probe.read_text(encoding="utf-8") == "BACKYARD_NATIVE_EXTERNAL_CWD"
    finally:
        probe.unlink()
        external.rmdir()


@pytest.fixture
def read_terminal_uri(terminal_runtime: WorkspaceToolRuntime):
    container, _, _ = terminal_runtime
    middleware = FilesystemMiddleware(backend=build_workspace_backend(container.workspace_root))
    configure_workspace_filesystem_tools(
        middleware, workspace_root=container.workspace_root,
        resource_navigation=container.resource_navigation, text_mutations=container.text_mutations,
    )
    tool = next(tool for tool in middleware.tools if tool.name == "read_file")

    async def read(uri: str, *, synchronous: bool = False) -> ToolMessage:
        call_id = f"read_{uuid4().hex}"
        call = {"type": "tool_call", "name": "read_file", "id": call_id,
                "args": {"path": uri, "runtime": SimpleNamespace(tool_call_id=call_id)}}
        return await asyncio.to_thread(tool.invoke, call) if synchronous else await tool.ainvoke(call)

    yield read


@pytest.mark.asyncio
async def test_real_terminal_tool_projects_plain_text_without_changing_pty_snapshot(
    terminal_runtime: WorkspaceToolRuntime, read_terminal_uri,
) -> None:
    container, session_id, context = terminal_runtime
    execute = create_exec_command_tool(
        session_id, terminal_owner=container.terminal_resource_owner, invocation_context=context,
    )
    node = shutil.which("node")
    assert node is not None
    # 源命令只带 Base64；真实 PTY 回显不会被误认成探针的标准输出。
    data = "\x1b]0;BACKYARD_PROBE_TITLE\x07\x1b[32m中文输出\x1b[0m\r\n"
    payload = base64.b64encode(data.encode()).decode("ascii")
    command = [node, "-e", f"process.stdout.write(Buffer.from('{payload}','base64'))"]
    result = await execute.ainvoke({
        "cmd": subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command),
        "retention_scope": "workspace", "tty": True,
    })
    assert result["exit_code"] == 0
    assert "中文输出" in result["output"]
    assert "\x1b" not in result["output"]
    assert "BACKYARD_PROBE_TITLE" not in result["output"]
    rid = parse_resource_uri(result["uri"]).logical_name
    assert result["uri"] == (
        f"backyard://{require_current_gateway_id('终端测试')}/workspace/{container.terminal_resource_owner.workspace_id}/resources/terminal/{rid}"
    )
    for synchronous in (False, True):
        read = await read_terminal_uri(result["uri"], synchronous=synchronous)
        assert read.status == "success" and "中文输出" in read.content, read.content
        assert "\x1b" not in read.content and "BACKYARD_PROBE_TITLE" not in read.content
    snapshot = await container.terminal_plugin_client.get_resource(rid)
    assert re.search(r"\x1b\[[0-9;]*32m", snapshot["buffer"])


@pytest.mark.asyncio
async def test_real_terminal_tool_uses_one_cwd_for_native_paths_and_directory_uri(
    terminal_runtime: WorkspaceToolRuntime, caplog: pytest.LogCaptureFixture,
) -> None:
    container, session_id, context = terminal_runtime
    owner = container.terminal_resource_owner
    directory = owner.workspace_root / "附件处理 with spaces"
    directory.mkdir()
    original = directory / "probe.txt"
    original.write_text("BACKYARD_SHARED_DIRECTORY_INPUT", encoding="utf-8")
    uri = resource_display_uri(
        scope="workspace", scope_id=owner.workspace_id, kind="files",
        tail_segments=("root", directory.name), gateway_authority=require_current_gateway_id("终端目录"),
    )
    execute = create_exec_command_tool(
        session_id, terminal_owner=owner, invocation_context=context,
    )
    node = shutil.which("node")
    assert node is not None
    # 同一读写负载交给原生Node；不让POSIX分号语法替cmd.exe决定测试结果。
    command = [node, "--input-type=module", "-e", (
        "import { readFileSync, writeFileSync } from 'node:fs'; "
        "process.stdout.write(readFileSync('probe.txt')); "
        "process.stdout.write('backyard://literal-command-text'); "
        "writeFileSync('output.txt', 'BACKYARD_DERIVED_OUTPUT');"
    )]
    command_text = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
    receipts: list[dict[str, object]] = []
    completed_ids: set[str] = set()
    for workdir in (directory.name, str(directory), None):
        result = await execute.ainvoke({
            "cmd": command_text,
            "workdir": workdir if workdir is not None else receipts[0]["workdir_uri"], "yield_time_ms": 1000,
        })
        assert result["exit_code"] == 0
        assert "BACKYARD_SHARED_DIRECTORY_INPUT" in result["output"]
        assert "backyard://literal-command-text" in result["output"]
        assert result["cwd_relative"] == directory.name
        assert result["workdir_uri"] == uri
        assert str(owner.workspace_root) not in json.dumps(result)
        assert (directory / "output.txt").read_text() == "BACKYARD_DERIVED_OUTPUT"
        (directory / "output.txt").unlink()
        assert "uri" not in result and "terminal_id" not in result
        rid, = set(owner._store.ids()) - completed_ids
        completed_ids.add(rid)
        record = await owner.get_resource(rid)
        assert record["status"] == "deleted"
        assert record["reconciliation_status"] == "verified"
        assert owner._leases.leases_for_resource(rid) == []
        receipts.append(result)
    assert len(completed_ids) == 3
    assert original.read_text(encoding="utf-8") == "BACKYARD_SHARED_DIRECTORY_INPUT"
    if os.name != "nt":
        native_directory = owner.workspace_root / "build:" / "debug"
        native_directory.mkdir(parents=True)
        (native_directory / "probe.txt").write_text("BACKYARD_NATIVE_COLON_DIRECTORY", encoding="utf-8")
        for workdir in ("build://debug", str(owner.workspace_root) + "/build://debug"):
            result = await execute.ainvoke({"cmd": "cat probe.txt", "workdir": workdir, "yield_time_ms": 1000})
            assert result["exit_code"] == 0
            assert "BACKYARD_NATIVE_COLON_DIRECTORY" in result["output"]
            assert result["cwd_relative"] == "build:/debug"
            assert str(owner.workspace_root) not in json.dumps(result)
            assert "uri" not in result and "terminal_id" not in result
            rid, = set(owner._store.ids()) - completed_ids
            completed_ids.add(rid)
            assert (await owner.get_resource(rid))["status"] == "deleted"
            assert owner._leases.leases_for_resource(rid) == []
            receipts.append(result)
    state_files = [
        owner._store.path, owner.workspace_root / ".bkyd/resources.sqlite",
        owner.workspace_root / ".bkyd/terminal-manager/terminals.sqlite",
    ]
    def persisted_states() -> dict[Path, object]:
        return {path: read_terminal_state(path) if path.name == "terminals.sqlite" else path.read_bytes() for path in state_files}

    before = persisted_states()
    rejected_uris = [
        resource_display_uri(
            scope="workspace", scope_id=str(uuid4()), kind="files", tail_segments=("root",),
        ),
        resource_display_uri(
            scope="workspace", scope_id=owner.workspace_id, kind="files", tail_segments=("root",),
            gateway_authority="gateway_abcdef0123456789abcdef0123456789",
        ),
        uri + "/%2Fetc",
    ]
    for rejected_uri in rejected_uris:
        with pytest.raises(ValueError):
            await execute.ainvoke({"cmd": "printf SHOULD_NOT_RUN > unexpected.txt", "workdir": rejected_uri})
        assert persisted_states() == before
    if os.name != "nt":
        # 真实符号链接环经 Path.resolve 抛出含本机路径的 RuntimeError。
        loop = directory / "loop"
        loop.symlink_to("loop")
        try:
            rejected = await execute.ainvoke({"cmd": "printf SHOULD_NOT_RUN", "workdir": uri + "/loop"})
            assert json.loads(rejected)["status"] == "error"
            assert "Terminal 目录 URI 解析失败" in str(rejected)
            assert str(owner.workspace_root) not in str(rejected)
            diagnostic = next(record for record in caplog.records if record.name == "app.core.failures"
                              and "stage=terminal_workdir" in record.getMessage())
            detail = diagnostic.getMessage()
            assert "RuntimeError: 文件路径解析失败: stage=native-path-resolution" in detail
            assert "原因: RuntimeError: Symlink loop" in detail and str(loop) in detail
            assert persisted_states() == before
        finally:
            loop.unlink()
    assert set(owner._store.ids()) == completed_ids
    assert not (directory / "unexpected.txt").exists()
    artifacts = TestRunContext.from_test_file(Path(__file__)).artifacts_dir
    (artifacts / f"directory-uri-cwd-{uuid4().hex}.json").write_text(
        json.dumps({"uri": uri, "receipts": receipts, "rejected_uris": rejected_uris}, ensure_ascii=False, indent=2), encoding="utf-8",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [0, 9])
async def test_real_tool_acceptance_owner_lease_pty_and_final_receipt(
    terminal_runtime: WorkspaceToolRuntime, exit_code: int
) -> None:
    container, session_id, context = terminal_runtime
    owner = container.terminal_resource_owner
    execute = create_exec_command_tool(
        session_id, terminal_owner=owner, invocation_context=context
    )
    write = create_write_stdin_tool(
        session_id, terminal_owner=owner, invocation_context=context
    )
    result = await execute.ainvoke(
        {
            "cmd": (
                "command -v rg; printf 'BACKYARD_TERMINAL_OK\\n'; read value; "
                "printf 'BACKYARD_STDIN:%s\\n' \"$value\"; "
                f"printf '%016000d\\nBACKYARD_TAIL\\n' 0; exit {exit_code}"
            ),
            "yield_time_ms": 1000, "tty": True,
        }
    )
    assert "exit_code" not in result
    assert result["status"] == "running"
    rid = parse_resource_uri(result["uri"]).logical_name
    assert result["uri"] == owner.terminal_uri(rid)
    assert (
        "BACKYARD_TERMINAL_OK" in result["output"]
        and "__BACKYARD_CMD_" not in result["output"]
    )
    assert str(Path.cwd() / "out/native/ripgrep/rg") in result["output"].splitlines()
    resource = await owner.get_resource(rid)
    assert resource["source_thread"] == {
        "session_id": session_id,
        "thread_id": context.thread_binding.thread_id,
    }
    assert "thread_associations" not in resource
    assert resource["retention_scope"] == "thread"
    assert resource["last_command_exit_code"] is None
    completed = await write.ainvoke(
        {
            "uri": result["uri"],
            "chars": "backyard-input\r",
            "yield_time_ms": 1000,
        }
    )
    assert "BACKYARD_STDIN:backyard-input" in completed["output"]
    assert "BACKYARD_TAIL" in completed["output"]
    assert "仅显示首尾" in completed["output"]
    assert len(completed["output"].encode()) <= 8_000 < completed["original_token_count"] * 4
    assert completed["exit_code"] == exit_code
    assert completed["status"] == ("error" if exit_code else "success")
    assert isinstance(completed["exit_code"], int)
    assert completed["chunk_id"] != result["chunk_id"]
    assert (await owner.get_resource(rid))["status"] == "deleted"
    assert owner._leases.leases_for_resource(rid) == []


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="以 /proc 核实真正持有 PTY 的原生进程")
async def test_retained_command_keeps_same_pty_after_thread_idle_unload(
    terminal_runtime: WorkspaceToolRuntime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    container, session_id, context = terminal_runtime
    thread_id = context.thread_binding.thread_id
    tracker = container.thread_residency_tracker
    clock = [0.]
    monkeypatch.setattr(tracker, "_clock", lambda: clock[0])
    lease = await tracker.acquire(
        MutationIntentOwner(session_id, thread_id), require_current_execution_admission(),
        "retained-terminal", lambda _session, _thread, _scope: object(),
    )
    lease.release()
    owner = container.terminal_resource_owner
    execute = create_exec_command_tool(session_id, terminal_owner=owner, invocation_context=context)
    release = owner.workspace_root / "terminal-finish"
    started = await execute.ainvoke({
        "cmd": "while [ ! -f terminal-finish ]; do sleep 0.1; done; printf 'UNLOAD_KEPT_PTY\\n'; exit 9",
        "retention_scope": "workspace", "yield_time_ms": 250, "tty": True,
    })
    rid = parse_resource_uri(started["uri"]).logical_name
    assert started["uri"] == owner.terminal_uri(rid) and started["status"] == "running"
    before = await owner.get_resource(rid)
    pid = int(before["os_pid"])
    assert pid > 0 and pid == before["os_pid"]
    proc_stat = Path(f"/proc/{pid}/stat")
    start_time = proc_stat.read_text().rsplit(") ", 1)[1].split()[19]
    temporary = await owner.create_terminal(
        session_id=session_id, thread_id=thread_id, holder_id="request:temporary", operation_id="temporary",
    )
    clock[0] = 1800.
    assert len(await tracker.sweep()) == 1
    assert tracker.snapshot(session_id, thread_id).residency == "cold"
    assert (await owner.get_resource(temporary["resource_id"]))["status"] == "deleted"
    kept = await owner.get_resource(rid)
    assert kept["source_thread"] == before["source_thread"] and kept["status"] == "running" and kept["os_pid"] == pid
    assert proc_stat.read_text().rsplit(") ", 1)[1].split()[19] == start_time
    release.touch()
    async with asyncio.timeout(10):
        while True:
            finished = await owner.get_resource(rid)
            if finished["status"] == "completed" and finished["reconciliation_status"] == "verified":
                break
            await asyncio.sleep(0.1)
    assert finished["last_command_exit_code"] == 9
    native = await owner._transport.read_terminal(rid)
    assert "UNLOAD_KEPT_PTY" in native["output"]
    if proc_stat.exists():
        fields = proc_stat.read_text().rsplit(") ", 1)[1].split()
        assert fields[19] != start_time or fields[0] in {"Z", "X"}


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_runtime", ["capacity"], indirect=True)
async def test_capacity_refusal_from_real_terminal_owner_reaches_user_and_agent(
    terminal_runtime: WorkspaceToolRuntime,
) -> None:
    container, session_id, context = terminal_runtime
    thread_id = context.thread_binding.thread_id
    owner = container.terminal_resource_owner
    first = await owner.create_terminal(
        session_id=session_id, thread_id=thread_id, retention_scope="workspace",
        holder_id="request:capacity-existing", operation_id="capacity-existing",
    )
    first_id = first["resource_id"]
    assert first["status"] == "running"
    (owner.workspace_root / "terminal-capacity-full").touch()
    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    app.add_exception_handler(HTTPException, workspace_http_exception_handler)
    app.include_router(resource_router, prefix="/api/v1")
    app.dependency_overrides[get_terminal_resource_owner] = lambda: owner
    app.dependency_overrides[verify_local_token] = lambda: "local-test-token"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://terminal.test") as client:
        denied = await client.post("/api/v1/resources/terminals", json={"session_id": session_id, "thread_id": thread_id})
    assert denied.status_code == 409, denied.text
    assert denied.headers["X-Request-ID"] == denied.json()["request_id"]
    detail = denied.json()["detail"]
    assert detail["code"] == "terminal_workspace_execution_limit_exceeded"
    assert detail["outcome"] == "not_created" and detail["limit"] == 64
    execute = create_exec_command_tool(session_id, terminal_owner=owner, invocation_context=context)
    rejected = await execute.ainvoke({
        "name": execute.name, "type": "tool_call", "id": context.require_tool_call_id(),
        "args": {"cmd": "echo must-not-run > terminal-forbidden"},
    })
    assert isinstance(rejected, ToolMessage) and rejected.status == "error"
    feedback = json.loads(rejected.content)
    assert (feedback["code"], feedback["limit"], feedback["submission"]) == (
        detail["code"], detail["limit"], "not_dispatched",
    )
    assert not (owner.workspace_root / "terminal-forbidden").exists()
    remaining, = await owner.list_resources()
    assert remaining["resource_id"] == first_id and remaining["status"] == "running"
    assert remaining["os_pid"] == first["os_pid"]


@pytest.mark.asyncio
async def test_actual_python_crash_stopped_pty_settles_persisted_lease_and_allows_cleanup(
    request: pytest.FixtureRequest,
    terminal_workspace_root_path: str,
    monkeypatch: pytest.MonkeyPatch,
    prepared_developer_tools_package: Path,
) -> None:
    from app.container import WorkspaceContainerRegistry
    from app.core.mounted_workspaces import MountedWorkspace, MountedWorkspaceRegistry
    from app.core.path_utils import catalog_provider_scope
    from app.core.workspace_identity import load_or_create_workspace_id

    root = Path(terminal_workspace_root_path)
    port = integration_ports_for_file(Path(request.node.path)).port(40)
    child = dedent(r"""
        import asyncio, json, os, sys
        from pathlib import Path
        from app.core.turn_execution_scope import get_current_turn_execution_scope
        from tests.support.workspace_tool_runtime import workspace_tool_runtime
        async def crash():
            root = Path(sys.argv[1])
            async with workspace_tool_runtime(root) as (container, session_id, context):
                owner = container.terminal_resource_owner
                scope = get_current_turn_execution_scope()
                async with owner.operation(
                    session_id=session_id, thread_id=context.thread_binding.thread_id,
                    holder_id=scope.turn_stream_id, operation_id=context.require_tool_call_id(),
                ) as operation:
                    created = await operation.create_terminal(retention_scope="thread", title="真实崩溃租约")
                    rid = created["resource_id"]
                    stopped = await operation.kill_terminal(rid)
                    assert stopped["terminal"]["status"] == "terminated"
                    leases = owner._leases.leases_for_resource(rid)
                    assert len(leases) == 1 and leases[0].status == "active"
                    print(json.dumps({"rid":rid, "session_id":session_id, "lease_id":leases[0].lease_id}), flush=True)
                    # 真正退出 Python，跳过 operation/Turn/lifespan 的所有 finally。
                    os._exit(71)
        asyncio.run(crash())
    """)
    run = TestRunContext.from_test_file(Path(request.node.path))
    home = run.backyard_home_for_node(request.node.nodeid)
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    async with developer_tools_gateway_for_workspace(
        workspace_root=root, artifacts_dir=run.artifacts_dir, gateway_port=port, backyard_home=home,
        plugin_id="terminal",
        prepared_package_root=prepared_developer_tools_package,
    ) as plugin:
        monkeypatch.setenv("BACKYARD_GATEWAY_URL", plugin.gateway_url)
        crashed = await asyncio.to_thread(
            subprocess.run, ["uv", "run", "--no-sync", "python", "-c", child, str(root)],
            capture_output=True, text=True, timeout=45, check=False,
        )
        assert crashed.returncode == 71, crashed.stderr
        identity = json.loads(crashed.stdout.splitlines()[-1])
        persisted = read_lease_snapshot(root / ".bkyd" / "resources.sqlite")
        assert next(lease for lease in persisted["leases"] if lease["lease_id"] == identity["lease_id"])["status"] == "active"
        workspace_id = load_or_create_workspace_id(root)
        with (
            WorkspaceContainerRegistry(
                mounted_workspaces=MountedWorkspaceRegistry([MountedWorkspace(workspace_id, root)]),
                project_root=Path.cwd(),
            ) as registry,
            catalog_provider_scope(registry),
        ):
            container = registry.get(workspace_id)
            owner = container.terminal_resource_owner
            try:
                recovered = await owner.get_resource(identity["rid"])
                assert recovered["status"] == "terminated"
                assert recovered["reconciliation_status"] == "verified"
                assert owner._leases.get_lease(identity["lease_id"]).status == "settled"
                await owner.cleanup_session(identity["session_id"])
                assert (await owner.get_resource(identity["rid"]))["status"] == "deleted"
                assert owner._leases.leases_for_resource(identity["rid"]) == []
            finally:
                await container.terminal_plugin_client.aclose()
                container.workspace_activity_service.store.close()
                container.session_catalog.close()



@pytest.mark.asyncio
@pytest.mark.parametrize("delete_happened", [True, False])
async def test_real_tracker_same_generation_retry_requires_confirmed_pty_termination(
    terminal_runtime: WorkspaceToolRuntime, monkeypatch: pytest.MonkeyPatch,
    delete_happened: bool,
) -> None:
    from app.core.execution_admission_context import require_current_execution_admission
    from app.domain.itemized.mutation_intents import MutationIntentOwner

    container, session_id, context = terminal_runtime
    owner = container.terminal_resource_owner
    tracker = owner._thread_release_fence.__self__
    moment = [0.0]
    monkeypatch.setattr(tracker, "_clock", lambda: moment[0])
    thread_id = context.thread_binding.thread_id
    # graph 值与恢复无关；真实 committed admission、tracker generation 和 scope 保留。
    lease = await tracker.acquire(
        MutationIntentOwner(session_id, thread_id), require_current_execution_admission(),
        "recovery-transport-proof", lambda _session, _thread, _scope: object(),
    )
    generation = lease.generation
    lease.release()
    resource = await owner.create_terminal(
        session_id=session_id, thread_id=thread_id,
        holder_id="request:recovery-proof", operation_id="recovery-create",
    )
    rid = resource["resource_id"]
    original = owner._transport.delete_resource
    calls = []
    async def lost_response(resource_id: str) -> dict[str, object]:
        calls.append(resource_id)
        if len(calls) > 1:
            return await original(resource_id)
        if delete_happened:
            await original(resource_id)
        raise ConnectionError("真实 Node DELETE 回执断开")
    monkeypatch.setattr(owner._transport, "delete_resource", lost_response)
    moment[0] = 1800.0
    with pytest.raises(ConnectionError):
        await tracker.sweep()
    state = tracker._states[(session_id, thread_id)]
    assert state.generation == generation and state.runtime.closing is False
    assert state.runtime.lifetime_scope.state == "open"
    discovered = owner._store.get(rid)
    assert discovered is not None and discovered.reconciliation_status == "unknown"
    if not delete_happened:
        assert (await owner._transport.get_resource(rid))["status"] == "running"
    completed = await tracker.sweep()
    assert len(completed) == 1
    assert calls == ([rid] if delete_happened else [rid, rid])
    final = owner._store.get(rid)
    assert final is not None and final.reconciliation_status == "verified"
    assert final.status == "deleted"
    assert final.owner_revision == discovered.owner_revision + (0 if delete_happened else 1)
    assert owner._leases.leases_for_resource(rid) == []
    assert (session_id, thread_id) not in tracker._states
    assert await owner.list_resources() == []

@pytest.mark.skipif(sys.platform != "linux", reason="核对真实 PTY、Shell 与持有者进程")
async def test_handoff_by_uri_keeps_distinct_readers_and_source_cleanup(terminal_runtime: WorkspaceToolRuntime, read_terminal_uri) -> None:
    container, sid, source = terminal_runtime
    owner = container.terminal_resource_owner
    execute = create_exec_command_tool(sid, terminal_owner=owner, invocation_context=source)
    original = await execute.ainvoke({
        "cmd": "echo HANDOFF_READY; read value; echo RECEIVED_$value; exit 7", "yield_time_ms": 250, "tty": True,
    })
    rid = parse_resource_uri(original["uri"]).logical_name
    read = create_write_stdin_tool(sid, terminal_owner=owner, invocation_context=source)
    output = original["output"]
    async with asyncio.timeout(10):
        while "HANDOFF_READY" not in output:
            output += (await read.ainvoke({"uri": owner.terminal_uri(rid), "yield_time_ms": 250}))["output"]
    before = await owner.get_resource(rid)
    async with workspace_tool_session(container) as (_, peer_sid, peer):
        write = create_write_stdin_tool(peer_sid, terminal_owner=owner, invocation_context=peer)
        async with owner.operation(session_id=peer_sid, thread_id=peer.thread_binding.thread_id,
                                   holder_id="handoff", operation_id="discover") as operation:
            assert await operation.list_resources() == []
        uri = original["uri"]
        preview = await read_terminal_uri(uri)
        assert preview.status == "success" and "HANDOFF_READY" in preview.content, preview.content
        reply = await write.ainvoke({"uri": uri, "chars": "FROM_B\r", "yield_time_ms": 1500})
        assert reply["uri"] == uri
        assert "HANDOFF_READY" in reply["output"] and "RECEIVED_FROM_B" in reply["output"]
        assert reply["exit_code"] == 7
        async with asyncio.timeout(10):
            while (finished := await owner.get_resource(rid))["status"] == "running":
                await asyncio.sleep(0.05)
        retained = await read_terminal_uri(uri)
        assert retained.status == "success" and "RECEIVED_FROM_B" in retained.content, retained.content
        finished = await owner.get_resource(rid)
        assert finished["status"] == "completed" and not finished["completion_observed_by_model"]
        assert finished["source_thread"] == before["source_thread"]
        assert finished["owner_revision"] == before["owner_revision"]
        assert (await write.ainvoke({"uri": owner.terminal_uri(rid)}))["output"] == ""
    reply = await read.ainvoke({"uri": owner.terminal_uri(rid)})
    assert "RECEIVED_FROM_B" in reply["output"] and "HANDOFF_READY" not in reply["output"]
    assert reply["exit_code"] == 7
    assert (await owner.get_resource(rid))["status"] == "deleted"
    assert (await read_terminal_uri(uri)).status == "error"


@pytest.mark.skipif(sys.platform != "linux", reason="核对真实 PTY 和 Shell")
async def test_peer_promotes_without_joining_or_restarting(terminal_runtime: WorkspaceToolRuntime) -> None:
    container, sid, source = terminal_runtime
    owner = container.terminal_resource_owner
    original = await owner.create_terminal(
        session_id=sid, thread_id=source.thread_binding.thread_id,
        holder_id="handoff", operation_id="shell",
    )
    rid = original["terminal_id"]
    async with workspace_tool_session(container) as (_, peer_sid, peer):
        write = create_write_stdin_tool(peer_sid, terminal_owner=owner, invocation_context=peer)
        kept = await write.ainvoke({"uri": owner.terminal_uri(rid), "keep_in_workspace": True})
        assert kept["retention_scope"] == "workspace"
        assert await owner.cleanup_session(peer_sid, action="stop") == 0
        assert (await owner.get_resource(rid))["source_thread"] == original["source_thread"]
    await owner.cleanup_session(sid)
    after = await owner.get_resource(rid)
    assert after["os_pid"] == original["os_pid"] and after["status"] == "running"
    assert after["source_thread"] == original["source_thread"]
    async with (
        workspace_tool_session(container) as (_, peer_sid, peer),
        owner.operation(session_id=peer_sid, thread_id=peer.thread_binding.thread_id,
                        holder_id="handoff", operation_id="kill") as operation,
    ):
        assert (await operation.kill_terminal(rid))["killed"]


@pytest.mark.skipif(sys.platform != "linux", reason="本机 Linux PTY 与 Chromium")
async def test_two_viewers_and_two_agents_share_one_output(
    request: pytest.FixtureRequest, terminal_workspace_root_path: str, prepared_developer_tools_package: Path,
) -> None:
    from time import monotonic

    import psutil

    from tests.support.paths import chromium_temporary_environment
    from tests.support.workspace_tool_runtime import workspace_tool_runtime

    root = Path(terminal_workspace_root_path)
    run = TestRunContext.from_test_file(Path(request.node.path))
    artifact = run.artifacts_dir
    marker = uuid4().hex
    async with (
        developer_tools_gateway_for_workspace(
            workspace_root=root, artifacts_dir=artifact, gateway_port=integration_ports_for_file(Path(request.node.path)).port(40),
            backyard_home=run.backyard_home_for_node(request.node.nodeid), plugin_id="terminal",
            prepared_package_root=prepared_developer_tools_package,
        ) as gateway,
        workspace_tool_runtime(root, gateway_id=gateway.gateway_id) as (container, sid, source),
    ):
        owner = container.terminal_resource_owner
        tid = source.thread_binding.thread_id
        shell = await owner.create_terminal(session_id=sid, thread_id=tid, holder_id="views", operation_id="start")
        rid = shell["terminal_id"]
        grants = [await owner.transport_grant(
            rid, expected_revision=shell["owner_revision"],
            holder_id="views", operation_id=f"grant-{i}",
        ) for i in range(3)]
        process = psutil.Process(int(gateway.instance["process_id"]))
        async def memory():
            snapshot = await owner.get_resource(rid)
            return {"owner_rss": psutil.Process().memory_info().rss, "plugin_rss": process.memory_info().rss,
                    "buffer_bytes": len(snapshot["buffer"].encode()), "client_count": snapshot["client_count"]}
        before = await memory()
        url = f"{gateway.websocket_url}&target_gateway_id={gateway.gateway_id}&token={gateway.client.headers['X-Local-Token']}"
        with chromium_temporary_environment(run.runtime_root_for_node(request.node.nodeid) / "chromium") as temporary:
            viewers = await asyncio.create_subprocess_exec(
                "node", "tests/support/terminal_runtime/terminal_readers.mjs", stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, env={**os.environ, **temporary,
                    "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")},
            )
            try:
                viewers.stdin.write((json.dumps({"terminalId": rid, "url": url, "marker": marker,
                    "grants": [grant["grant_token"] for grant in grants]}) + "\n").encode())
                attached = json.loads(await asyncio.wait_for(viewers.stdout.readline(), 15))
                first = create_write_stdin_tool(sid, terminal_owner=owner, invocation_context=source)
                assert "USER_" + marker in (await first.ainvoke({"uri": owner.terminal_uri(rid)}))["output"]
                async with workspace_tool_session(container) as (_, peer_sid, peer):
                    second = create_write_stdin_tool(peer_sid, terminal_owner=owner, invocation_context=peer)
                    assert "USER_" + marker in (await second.ainvoke({"uri": owner.terminal_uri(rid)}))["output"]
                    after = await memory()
                    assert after["client_count"] == 2
                    ids, durations = [], []
                    async def observe(response: httpx.Response) -> None:
                        if response.request.url.path.endswith("/read"):
                            ids.append(response.headers["X-Request-ID"])
                    hooks = container.config_service.gateway_requests.client.event_hooks["response"]
                    hooks.append(observe)
                    try:
                        for index in range(20):
                            started = monotonic()
                            reply = await second.ainvoke({"uri": owner.terminal_uri(rid)})
                            durations.append(round((monotonic() - started) * 1000, 2))
                            assert reply["status"] == "interactive" and reply["output"] == ""
                    finally:
                        hooks.remove(observe)
                    assert len(set(ids)) == len(ids) == len(durations)
                    assert after["buffer_bytes"] == (await memory())["buffer_bytes"]
                    await second.ainvoke({"uri": owner.terminal_uri(rid), "chars": f"printf 'AGENT_%s\\n' '{marker}'\r"})
                    viewers.stdin.write(b"continue\n")
                    viewers.stdin.close()
                    reopened = json.loads(await asyncio.wait_for(viewers.stdout.readline(), 15))
                    assert await asyncio.wait_for(viewers.wait(), 10) == 0
                assert await owner.cleanup_session(peer_sid, action="stop") == 0
                assert await owner.cleanup_session(peer_sid) == 0
                assert (await owner.get_resource(rid))["os_pid"] == shell["os_pid"]
                assert (await memory())["client_count"] == 0
                tail = (await first.ainvoke({"uri": owner.terminal_uri(rid)}))["output"]
                assert "PEER_" + marker in tail and "AGENT_" + marker in tail
                assert (await owner.get_resource(rid))["source_thread"] == shell["source_thread"]
                ordered = sorted(durations)
                report = {"before": before, "after": after, "request_ids": ids, "durations_ms": durations,
                          "p50": ordered[9], "p95": ordered[18], "max": ordered[19], **attached, **reopened,
                          "head": (await asyncio.to_thread(subprocess.check_output, ["git", "rev-parse", "HEAD"], text=True)).strip()}
                (artifact / "terminal-readers.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
                assert ordered[18] <= 500 and ordered[19] <= 1500
            finally:
                if viewers.returncode is None:
                    viewers.terminate()
                    await viewers.wait()
