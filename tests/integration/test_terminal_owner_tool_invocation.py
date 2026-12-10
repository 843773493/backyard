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
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from langchain_core.messages import ToolMessage

from app.abstractions.terminal.resources import TerminalRequestError
from app.agents.tools.terminal import create_exec_command_tool, create_write_stdin_tool
from app.api.deps import get_terminal_resource_owner, verify_local_token
from app.api.resources import router as resource_router
from app.core.execution_admission_context import require_current_execution_admission
from app.core.resource_uri import resource_display_uri
from app.core.trace_middleware import TraceMiddleware
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.main import workspace_http_exception_handler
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
from tests.support.workspace_tool_runtime import (
    WorkspaceToolRuntime,
)


@pytest.mark.asyncio
async def test_real_terminal_http_failures_keep_native_details_in_server_diagnostics(
    request: pytest.FixtureRequest,
    terminal_runtime: WorkspaceToolRuntime,
) -> None:
    container, _session_id, _context = terminal_runtime
    owner = container.terminal_resource_owner
    root = owner.workspace_root
    client = container.terminal_manager_client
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
            await client._json_request("POST", "/api/terminals", payload)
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
    state = read_terminal_state(root / ".boxteam/terminal-manager/terminals.sqlite")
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
    assert rejected_record.thread_associations == []
    assert owner._leases.leases_for_resource(rejected_record.resource_id) == []
    assert await owner.list_resources() == []
    run = TestRunContext.from_test_file(Path(request.node.path))
    logs = run.boxteam_home_for_node(request.node.nodeid) / "state/logs"
    diagnostic = "\n".join(path.read_text() for path in logs.rglob("*.log"))
    assert str(not_directory) in diagnostic
    assert "ENOENT" in diagnostic
    assert re.search(r"service=terminal pid=\d+ runtime_instance_id=[0-9a-f-]+ logger=terminal\.", diagnostic)
    assert f'workspace_id="{owner.workspace_id}"' in diagnostic


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_runtime", ["exit", "orphan", "missing"], indirect=True)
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
    state = read_terminal_state(root / ".boxteam/terminal-manager/terminals.sqlite")
    native, = state["terminals"]
    assert native["terminal_id"] == rid
    assert native["release_reason"] == "terminal_startup_failed"
    ledger = read_lease_snapshot(root / ".boxteam/resources.sqlite")
    lease, = [item for item in ledger["leases"] if item["resource_id"] == rid]
    original_lease_id = lease["lease_id"]
    receipt = error.creation_receipt
    assert receipt is not None
    assert receipt == {
        "resource_id": rid, "workspace_id": owner.workspace_id, "owner_revision": 1,
        "outcome": "failed", "resource": receipt["resource"],
    }
    assert native["status"] == "terminated" and native["reconciliation_status"] == "verified"
    assert isinstance(native["os_pid"], int) and native["os_pid"] > 0
    assert receipt["resource"]["os_pid"] == native["os_pid"]
    if mode != "missing":
        root_stat = (root / "startup-root.stat").read_text()
        assert int(root_stat.split(" ", 1)[0]) == native["os_pid"]
        assert int(root_stat.rsplit(") ", 1)[1].split()[3]) == native["os_pid"]
        if mode == "orphan":
            child_stat = (root / "startup-child.stat").read_text()
            assert int(child_stat.rsplit(") ", 1)[1].split()[3]) == native["os_pid"]
        for marker in root.glob("startup-*.stat"):
            original = marker.read_text()
            pid = int(original.split(" ", 1)[0])
            current_path = Path(f"/proc/{pid}/stat")
            if current_path.exists():
                current = current_path.read_text().rsplit(") ", 1)[1].split()
                expected = original.rsplit(") ", 1)[1].split()
                assert current[19] != expected[19] or current[0] in {"Z", "X"}, f"真实进程尚未停止: pid={pid}"
    unknown = lose_receipt
    assert owner._leases.get_lease(original_lease_id).status == ("reconcile_required" if unknown else "settled")
    assert record.reconciliation_status == ("unknown" if unknown else "verified")
    if lose_receipt:
        assert calls == [rid]
    # 新建领域 owner 从原文件恢复；不得重放 POST 或替产品填写终态。
    cold_leases = ExternalResourceLeaseLedger(state_path=root / ".boxteam/resources.sqlite")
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
    logs = TestRunContext.from_test_file(Path(__file__)).artifacts_dir
    diagnostic = "\n".join(path.read_text() for path in logs.glob("terminal-backend-*.stderr.log"))
    assert str(root) in diagnostic
    if mode == "missing":
        assert "missing-native-shell" in diagnostic and "exit_code=1" in diagnostic
        assert "No such file or directory" in native["buffer"]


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
    probe.write_text("BOXTEAM_NATIVE_EXTERNAL_CWD", encoding="utf-8")
    execute = create_exec_command_tool(
        session_id, terminal_owner=owner, invocation_context=context,
    )
    try:
        result = await execute.ainvoke({
            "cmd": "cat terminal-cwd-probe.txt", "workdir": str(external),
            "yield_time_ms": 1000,
        })
        assert "BOXTEAM_NATIVE_EXTERNAL_CWD" in result["output"]
        assert result["exit_code"] == 0
        assert str(root) not in json.dumps(result)
        assert str(external) not in json.dumps(result)
        assert probe.read_text(encoding="utf-8") == "BOXTEAM_NATIVE_EXTERNAL_CWD"
    finally:
        probe.unlink()
        external.rmdir()


@pytest.mark.asyncio
async def test_real_terminal_tool_projects_plain_text_without_changing_pty_snapshot(
    terminal_runtime: WorkspaceToolRuntime,
) -> None:
    container, session_id, context = terminal_runtime
    execute = create_exec_command_tool(
        session_id, terminal_owner=container.terminal_resource_owner, invocation_context=context,
    )
    node = shutil.which("node")
    assert node is not None
    # 源命令只带 Base64；真实 PTY 回显不会被误认成探针的标准输出。
    data = "\x1b]0;BOXTEAM_PROBE_TITLE\x07\x1b[32m中文输出\x1b[0m\r\n"
    payload = base64.b64encode(data.encode()).decode("ascii")
    command = [node, "-e", f"process.stdout.write(Buffer.from('{payload}','base64'))"]
    result = await execute.ainvoke({
        "cmd": subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command),
        "retention_scope": "workspace",
    })
    assert result["exit_code"] == 0
    assert "中文输出" in result["output"]
    assert "\x1b" not in result["output"]
    assert "BOXTEAM_PROBE_TITLE" not in result["output"]
    snapshot = await container.terminal_manager_client.get_resource(result["terminal_id"])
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
    original.write_text("BOXTEAM_SHARED_DIRECTORY_INPUT", encoding="utf-8")
    uri = resource_display_uri(
        scope="workspace", scope_id=owner.workspace_id, kind="files",
        tail_segments=("root", directory.name),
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
        "process.stdout.write('boxteam://literal-command-text'); "
        "writeFileSync('output.txt', 'BOXTEAM_DERIVED_OUTPUT');"
    )]
    command_text = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
    receipts: list[dict[str, object]] = []
    for workdir in (directory.name, str(directory), uri):
        result = await execute.ainvoke({
            "cmd": command_text,
            "workdir": workdir, "yield_time_ms": 1000,
        })
        assert result["exit_code"] == 0
        assert "BOXTEAM_SHARED_DIRECTORY_INPUT" in result["output"]
        assert "boxteam://literal-command-text" in result["output"]
        assert result["cwd_relative"] == directory.name
        assert str(owner.workspace_root) not in json.dumps(result)
        assert (directory / "output.txt").read_text() == "BOXTEAM_DERIVED_OUTPUT"
        (directory / "output.txt").unlink()
        record = await owner.get_resource(result["terminal_id"])
        assert record["status"] == "deleted"
        assert record["reconciliation_status"] == "verified"
        assert owner._leases.leases_for_resource(result["terminal_id"]) == []
        receipts.append(result)
    assert len({item["terminal_id"] for item in receipts}) == 3
    assert original.read_text(encoding="utf-8") == "BOXTEAM_SHARED_DIRECTORY_INPUT"
    if os.name != "nt":
        native_directory = owner.workspace_root / "build:" / "debug"
        native_directory.mkdir(parents=True)
        (native_directory / "probe.txt").write_text("BOXTEAM_NATIVE_COLON_DIRECTORY", encoding="utf-8")
        for workdir in ("build://debug", str(owner.workspace_root) + "/build://debug"):
            result = await execute.ainvoke({"cmd": "cat probe.txt", "workdir": workdir, "yield_time_ms": 1000})
            assert result["exit_code"] == 0
            assert "BOXTEAM_NATIVE_COLON_DIRECTORY" in result["output"]
            assert result["cwd_relative"] == "build:/debug"
            assert str(owner.workspace_root) not in json.dumps(result)
            assert (await owner.get_resource(result["terminal_id"]))["status"] == "deleted"
            assert owner._leases.leases_for_resource(result["terminal_id"]) == []
            receipts.append(result)
    state_files = [
        owner._store.path, owner.workspace_root / ".boxteam/resources.sqlite",
        owner.workspace_root / ".boxteam/terminal-manager/terminals.sqlite",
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
            with pytest.raises(RuntimeError) as rejected:
                await execute.ainvoke({"cmd": "printf SHOULD_NOT_RUN", "workdir": uri + "/loop"})
            assert "Terminal 目录 URI 解析失败" in str(rejected.value)
            assert str(owner.workspace_root) not in str(rejected.value)
            assert isinstance(rejected.value.__cause__, RuntimeError)
            assert "stage=native-path-resolution" in str(rejected.value.__cause__)
            assert str(owner.workspace_root) not in str(rejected.value.__cause__)
            native_error = rejected.value.__cause__.__cause__
            assert isinstance(native_error, RuntimeError) and str(loop) in str(native_error)
            diagnostic = next(record for record in caplog.records if record.name == "app.core.failures"
                              and "stage=terminal_workdir" in record.getMessage())
            assert diagnostic.exc_info is not None
            assert diagnostic.exc_info[1] is rejected.value.__cause__
            assert persisted_states() == before
        finally:
            loop.unlink()
    assert set(owner._store.ids()) == {item["terminal_id"] for item in receipts}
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
                "printf 'BOXTEAM_TERMINAL_OK\\n'; read value; "
                "printf 'BOXTEAM_STDIN:%s\\n' \"$value\"; "
                f"printf '%016000d\\nBOXTEAM_TAIL\\n' 0; exit {exit_code}"
            ),
            "yield_time_ms": 1000,
        }
    )
    assert "exit_code" not in result
    assert result["status"] == "running"
    assert result["session_id"] == result["terminal_id"]
    assert (
        "BOXTEAM_TERMINAL_OK" in result["output"]
        and "__BOXTEAM_CMD_" not in result["output"]
    )
    resource = await owner.get_resource(result["terminal_id"])
    assert resource["source_thread"] == {
        "session_id": session_id,
        "thread_id": context.thread_binding.thread_id,
    }
    assert resource["thread_associations"] == [resource["source_thread"]]
    assert resource["retention_scope"] == "thread"
    assert resource["last_command_exit_code"] is None
    completed = await write.ainvoke(
        {
            "session_id": result["terminal_id"],
            "chars": "boxteam-input\r",
            "yield_time_ms": 1000,
        }
    )
    assert "BOXTEAM_STDIN:boxteam-input" in completed["output"]
    assert "BOXTEAM_TAIL" in completed["output"]
    assert "仅显示首尾" in completed["output"]
    assert len(completed["output"].encode()) <= 8_000 < completed["original_token_count"] * 4
    assert completed["exit_code"] == exit_code
    assert completed["status"] == ("error" if exit_code else "success")
    assert isinstance(completed["exit_code"], int)
    assert completed["chunk_id"] != result["chunk_id"]
    assert (await owner.get_resource(result["terminal_id"]))["status"] == "deleted"
    assert owner._leases.leases_for_resource(result["terminal_id"]) == []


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
        "retention_scope": "workspace", "yield_time_ms": 250,
    })
    rid = started["terminal_id"]
    assert started["session_id"] == rid and started["status"] == "running"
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
    assert kept["thread_associations"] == [] and kept["status"] == "running" and kept["os_pid"] == pid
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
    home = run.boxteam_home_for_node(request.node.nodeid)
    monkeypatch.setenv("BOXTEAM_HOME", str(home))
    async with developer_tools_gateway_for_workspace(
        workspace_root=root, artifacts_dir=run.artifacts_dir, gateway_port=port, boxteam_home=home,
        plugin_id="terminal",
        prepared_package_root=prepared_developer_tools_package,
    ) as plugin:
        monkeypatch.setenv("BOXTEAM_GATEWAY_URL", plugin.gateway_url)
        crashed = await asyncio.to_thread(
            subprocess.run, ["uv", "run", "--no-sync", "python", "-c", child, str(root)],
            capture_output=True, text=True, timeout=45, check=False,
        )
        assert crashed.returncode == 71, crashed.stderr
        identity = json.loads(crashed.stdout.splitlines()[-1])
        persisted = read_lease_snapshot(root / ".boxteam" / "resources.sqlite")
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
                await container.terminal_manager_client.aclose()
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
    from app.services.business.workspace_resources.owner import ResourceConflict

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
    discovered = await owner.list_resources()
    assert len(discovered) == 1 and discovered[0]["reconciliation_status"] == "unknown"
    if not delete_happened:
        with pytest.raises(ResourceConflict):
            await tracker.sweep()
        assert (await owner._transport.get_resource(rid))["status"] == "running"
        assert tracker._states[(session_id, thread_id)].generation == generation
        # 取得真实终态证据后再重试；不重放那次结果未知的 DELETE。
        await original(rid)
    completed = await tracker.sweep()
    assert len(completed) == 1
    assert calls == [rid]
    assert (session_id, thread_id) not in tracker._states
    assert await owner.list_resources() == []
