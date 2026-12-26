"""Node Debug 插件运行链的启动拒绝、未知结果和失效实例边界。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock

import pytest

from app.schemas.internal_v2.node_debug import (
    NodeDebugBreakpointRequest,
    NodeDebugConfigurationDraftRequest,
    NodeDebugDebuggerContributionDTO,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.node_debug.process.claim_runtime import (
    NodeDebugProcessLeaseIdentity,
)
from app.services.infrastructure.node_debug.process.launch_claim import (
    NodeDebugClaimRecoveryDecision,
    claim_marked,
    claim_running,
    claim_with_target_pid,
    new_launch_claim,
)
from app.services.infrastructure.node_debug.process.plugin_runtime import (
    NodeDebugPluginRuntime,
)
from app.services.infrastructure.node_debug.runtime_state import NodeDebugRuntime
from app.services.infrastructure.node_debug.service import NodeDebugService
from app.services.infrastructure.node_debug.session.session_store import (
    NodeDebugSessionStore,
)
from configs.installer import install_workspace_configuration
from tests.support.node_debug_dependencies import (
    node_debug_binding_snapshot,
    node_debug_file_paths,
    permissive_node_debug_session_admission,
)
from tests.unit.core.catalog_workspace_helper import (
    CatalogWorkspaceContext,
    build_catalog_workspace,
)


@dataclass
class DebugLaunchContext:
    workspace: CatalogWorkspaceContext
    store: NodeDebugSessionStore
    session_id: str
    thread_id: str
    service: NodeDebugService = field(init=False)

    def cold_service(self) -> NodeDebugService:
        root = self.workspace.workspace_root
        return NodeDebugService(
            workspace_root=root, file_paths=node_debug_file_paths(root),
            config_service=ConfigService(workspace_root=root),
            session_store=self.store,
            session_admission=permissive_node_debug_session_admission(),  # type: ignore[arg-type]
            external_resource_leases=ExternalResourceLeaseLedger(),
        )


@pytest.fixture
async def debug_launch_context(tmp_path: Path) -> AsyncIterator[DebugLaunchContext]:
    with build_catalog_workspace(tmp_path / "workspace") as workspace:
        install_workspace_configuration(workspace_root=workspace.workspace_root)
        session_id = await workspace.create_session("启动错误边界")
        (workspace.workspace_root / "entry.mjs").write_text("console.log(42);\n")
        store = NodeDebugSessionStore(
            workspace.resolver, workspace_debug_directory=workspace.workspace_root / ".bkyd/debug/node",
        )
        fixture = DebugLaunchContext(
            workspace, store, session_id, workspace.resolver.main_thread_id(session_id),
        )
        fixture.service = fixture.cold_service()
        try:
            yield fixture
        finally:
            await fixture.service.close()


@pytest.mark.asyncio
async def test_debug_control_connection_disables_ambient_websocket_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.infrastructure.node_debug.process import plugin_runtime

    failure = ConnectionError("控制通道不可达")
    connect = AsyncMock(side_effect=failure)
    monkeypatch.setattr(plugin_runtime, "connect", connect)
    monkeypatch.setattr(plugin_runtime, "get_gateway_local_token", lambda: "local-control-token")
    binding = node_debug_binding_snapshot()
    connection = SimpleNamespace(resolve_gateway_url=lambda: "http://control.invalid", resolve_timeout_seconds=lambda: 3)
    with pytest.raises(ConnectionError) as caught:
        await NodeDebugPluginRuntime.connect(binding=binding, workspace_id=binding.workspace_id,
            connection=connection, request_id="req-debug-control", run_id="run-control")
    assert caught.value is failure
    options = connect.await_args.kwargs
    assert options["proxy"] is None
    assert options["open_timeout"] == 3
    assert options["additional_headers"]["X-Request-ID"] == "req-debug-control"


@pytest.mark.asyncio
async def test_plugin_launch_rejection_is_not_replayed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = object.__new__(NodeDebugPluginRuntime)
    calls: list[str] = []
    rejection = RuntimeError("Debug 插件拒绝 launch")

    async def request(operation: str, _payload: dict[str, object]) -> dict[str, object]:
        calls.append(operation)
        raise rejection

    monkeypatch.setattr(runtime, "request", request)
    with pytest.raises(RuntimeError, match="拒绝 launch") as caught:
        await runtime.launch({"process_instance_id": "node-debug-proc-test"})
    assert caught.value is rejection
    assert calls == ["launch"]


@pytest.mark.asyncio
async def test_unknown_plugin_launch_result_is_not_replayed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = object.__new__(NodeDebugPluginRuntime)
    runtime.run_id = "run_test"
    calls: list[str] = []

    async def request(operation: str, _payload: dict[str, object]) -> dict[str, object]:
        calls.append(operation)
        if operation == "launch":
            raise TimeoutError("launch response lost")
        return {"run_id": "other_run", "status": "running"}

    monkeypatch.setattr(runtime, "request", request)
    with pytest.raises(RuntimeError, match="结果未知.*没有重放"):
        await runtime.launch({"process_instance_id": "node-debug-proc-test"})
    assert calls == ["launch", "status"]


@pytest.mark.asyncio
async def test_cancelled_wait_for_plugin_request_lock_leaves_no_pending_response() -> None:
    runtime = object.__new__(NodeDebugPluginRuntime)
    runtime._request_lock = asyncio.Lock()
    runtime._responses = {}
    runtime._socket = object()  # type: ignore[assignment]
    runtime.run_id = "run_test"
    runtime._request_id = "request_test"
    await runtime._request_lock.acquire()
    request = asyncio.create_task(runtime.request("status", {}))
    try:
        await asyncio.sleep(0)
        assert not runtime._responses
        request.cancel("等待插件连接锁")
        with pytest.raises(asyncio.CancelledError, match="等待插件连接锁"):
            await request
        assert not runtime._responses
    finally:
        runtime._request_lock.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["status", "inspector"])
async def test_failed_recovery_closes_backend_connection_without_stopping_target(
    debug_launch_context: DebugLaunchContext,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    fixture = debug_launch_context
    binding = node_debug_binding_snapshot().model_copy(
        update={"workspace_id": fixture.workspace.workspace_id}
    )
    claim = new_launch_claim(
        session_id=fixture.session_id,
        thread_id=fixture.thread_id,
        run_id="run_recovery_test",
        configuration_id=None,
        debugger_binding=binding,
        script_path="entry.mjs",
        args=[],
        node_executable="node",
        working_directory="",
        launch_profile_name=None,
        breakpoints=[],
    )

    class RuntimeConnection:
        closed = 0
        stopped = 0

        async def status(self) -> dict[str, object]:
            if failure_stage == "status":
                raise ConnectionError("状态查询断开")
            return {
                "run_id": claim.run_id,
                "process_instance_id": claim.process_instance_id,
                "status": "running",
                "pid": 43210,
            }

        async def close(self) -> None:
            self.closed += 1

        async def stop(self) -> dict[str, object]:
            self.stopped += 1
            return {"status": "exited"}

    connection = RuntimeConnection()

    async def connect(cls, **_kwargs: object) -> RuntimeConnection:
        return connection

    async def fail_inspector(_runtime: object) -> None:
        raise ConnectionError("Inspector 初始化失败")

    monkeypatch.setattr(
        NodeDebugPluginRuntime, "connect", classmethod(connect),
    )
    if failure_stage == "inspector":
        monkeypatch.setattr(fixture.service._inspector, "connect", fail_inspector)
    with pytest.raises(ConnectionError):
        await fixture.service._recover_debug_run(claim, stop=False)
    assert connection.closed == 1
    assert connection.stopped == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome,claim_phase,lease_status,audit_action",
    [
        ("execution_lost", "execution_lost", "active", "execution_lost"),
        ("settled", "settled", "settled", "execution_settled"),
    ],
)
async def test_plugin_run_recovery_records_audit_and_preserves_owner_lease(
    debug_launch_context: DebugLaunchContext,
    monkeypatch: pytest.MonkeyPatch,
    outcome: Literal["execution_lost", "settled"],
    claim_phase: Literal["execution_lost", "settled"],
    lease_status: Literal["active", "settled"],
    audit_action: Literal["execution_lost", "execution_settled"],
) -> None:
    fixture = debug_launch_context
    binding = node_debug_binding_snapshot().model_copy(
        update={"workspace_id": fixture.workspace.workspace_id}
    )
    claim = new_launch_claim(
        session_id=fixture.session_id,
        thread_id=fixture.thread_id,
        run_id="run_test",
        configuration_id=None,
        debugger_binding=binding,
        script_path="entry.mjs",
        args=[],
        node_executable="node",
        working_directory="",
        launch_profile_name=None,
        breakpoints=[],
    )
    claim = claim_running(claim_with_target_pid(claim, pid=43210))
    await fixture.service._claim_runtime.write_launch_claim(claim)
    lease = NodeDebugProcessLeaseIdentity.for_process_instance(
        session_id=fixture.session_id,
        thread_id=fixture.thread_id,
        process_instance_id=claim.process_instance_id,
    )
    leases = fixture.service._external_resource_leases
    leases.register_external(
        resource_id=lease.resource_id, kind="node_debug_process", lifetime_scope="session",
    )
    leases.acquire(
        resource_id=lease.resource_id, turn_stream_id=lease.holder_id,
        lease_id=lease.lease_id, operation_id=lease.operation_id,
    )

    async def missing_original_run(_claim: object, _stop: bool) -> NodeDebugClaimRecoveryDecision:
        return NodeDebugClaimRecoveryDecision(outcome, "原 Debug run 已不存在")

    monkeypatch.setattr(fixture.service._lifecycle, "_recover_run", missing_original_run)
    decision = await fixture.service._lifecycle.reconcile_persisted_claim(
        (fixture.session_id, fixture.thread_id)
    )
    assert decision == NodeDebugClaimRecoveryDecision(outcome, "原 Debug run 已不存在")
    persisted = fixture.store.read_launch_claim(fixture.session_id, fixture.thread_id)
    assert persisted is not None and persisted.phase == claim_phase
    assert persisted.process_instance_id == claim.process_instance_id
    lease_record = leases.get_lease(lease.lease_id)
    assert lease_record is not None and lease_record.status == lease_status
    manifest = fixture.store.read_manifest(fixture.session_id, fixture.thread_id)
    assert manifest is not None
    assert any(item.action == audit_action for item in manifest.actions)
    if outcome == "execution_lost":
        with pytest.raises(RuntimeError, match="phase=execution_lost"):
            fixture.service._assert_no_unsettled_claim(
                (fixture.session_id, fixture.thread_id), operation="启动新调试实例",
            )
    else:
        fixture.service._assert_no_unsettled_claim(
            (fixture.session_id, fixture.thread_id), operation="启动新调试实例",
        )


@pytest.mark.asyncio
async def test_deletion_drain_preserves_claim_the_plugin_can_no_longer_verify(
    debug_launch_context: DebugLaunchContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原插件无法核实 run 时，停止等待保留原 claim 和租约以便继续核实。"""
    fixture = debug_launch_context
    binding = node_debug_binding_snapshot().model_copy(
        update={"workspace_id": fixture.workspace.workspace_id}
    )
    claim = new_launch_claim(
        session_id=fixture.session_id,
        thread_id=fixture.thread_id,
        run_id="run_test",
        configuration_id=None,
        debugger_binding=binding,
        script_path="entry.mjs",
        args=[],
        node_executable="node",
        working_directory="",
        launch_profile_name=None,
        breakpoints=[],
    )
    claim = claim_marked(
        claim_with_target_pid(claim, pid=43210),
        phase="execution_lost",
        reason="原 Debug run 已不存在",
    )
    await fixture.service._claim_runtime.write_launch_claim(claim)
    lease = NodeDebugProcessLeaseIdentity.for_process_instance(
        session_id=fixture.session_id,
        thread_id=fixture.thread_id,
        process_instance_id=claim.process_instance_id,
    )
    leases = fixture.service._external_resource_leases
    leases.register_external(
        resource_id=lease.resource_id, kind="node_debug_process", lifetime_scope="session",
    )
    leases.acquire(
        resource_id=lease.resource_id, turn_stream_id=lease.holder_id,
        lease_id=lease.lease_id, operation_id=lease.operation_id,
    )

    async def missing_original_run(_claim: object, _stop: bool) -> NodeDebugClaimRecoveryDecision:
        return NodeDebugClaimRecoveryDecision("execution_lost", "原 Debug run 已不存在")

    original = fixture.store.read_launch_claim(fixture.session_id, fixture.thread_id)
    assert original is not None
    monkeypatch.setattr(fixture.service._lifecycle, "_recover_run", missing_original_run)
    decision = await fixture.service._lifecycle.reconcile_persisted_claim(
        (fixture.session_id, fixture.thread_id), stop=True,
    )
    assert decision is not None and decision.outcome == "execution_lost"
    persisted = fixture.store.read_launch_claim(fixture.session_id, fixture.thread_id)
    assert persisted == original
    lease_record = leases.get_lease(lease.lease_id)
    assert lease_record is not None and lease_record.status == "active"
    with pytest.raises(RuntimeError, match="phase=execution_lost"):
        fixture.service._assert_no_unsettled_claim(
            (fixture.session_id, fixture.thread_id), operation="删除 Session",
        )


@pytest.mark.asyncio
async def test_launch_records_only_the_last_breakpoint_at_the_same_location(
    debug_launch_context: DebugLaunchContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = debug_launch_context
    binding = node_debug_binding_snapshot().model_copy(update={"workspace_id": fixture.workspace.workspace_id})
    monkeypatch.setattr(fixture.service, "_workspace_id", binding.workspace_id)
    monkeypatch.setattr(fixture.service, "resolve_node_debugger_binding", AsyncMock(
        return_value=NodeDebugDebuggerContributionDTO(
            **binding.model_dump(), label="Node Inspector", configuration_schema={}, capabilities=[],
        ),
    ))

    async def stop() -> dict[str, object]:
        claim = fixture.store.read_launch_claim(fixture.session_id, fixture.thread_id)
        assert claim is not None
        return {"run_id": claim.run_id, "process_instance_id": claim.process_instance_id, "status": "exited"}

    plugin = SimpleNamespace(
        launch=AsyncMock(side_effect=RuntimeError("测试中止启动")), stop=stop, close=AsyncMock(),
    )
    monkeypatch.setattr(NodeDebugPluginRuntime, "connect", AsyncMock(return_value=plugin))

    with pytest.raises(RuntimeError, match="测试中止启动"):
        await fixture.service.start(
            session_id=fixture.session_id, thread_id=fixture.thread_id, path="entry.mjs", args=[],
            breakpoints=[
                NodeDebugBreakpointRequest(path="entry.mjs", line=1),
                NodeDebugBreakpointRequest(path="./entry.mjs", line=1, condition="false"),
            ],
            gateway_id=binding.gateway_id, request_id="request_duplicate_breakpoint",
        )

    state = await fixture.service.get_state(fixture.session_id, fixture.thread_id)
    claim = fixture.store.read_launch_claim(fixture.session_id, fixture.thread_id)
    assert claim is not None and claim.phase == "settled" and claim.breakpoints == state.breakpoints
    assert [(point.path, point.line, point.condition) for point in state.breakpoints] == [("entry.mjs", 1, "false")]
    assert fixture.service.list_workspace_configurations() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("already_lost", [False, True])
async def test_start_does_not_replace_an_unrecoverable_original_run(
    debug_launch_context: DebugLaunchContext,
    monkeypatch: pytest.MonkeyPatch,
    already_lost: bool,
) -> None:
    fixture = debug_launch_context
    binding = node_debug_binding_snapshot().model_copy(
        update={"workspace_id": fixture.workspace.workspace_id}
    )
    claim = new_launch_claim(
        session_id=fixture.session_id, thread_id=fixture.thread_id,
        run_id="run_unrecoverable", configuration_id=None,
        debugger_binding=binding, script_path="entry.mjs", args=[],
        node_executable="node", working_directory="", launch_profile_name=None,
        breakpoints=[],
    )
    reason = "原 Debug 插件状态无法核实"
    if already_lost:
        claim = claim_marked(claim, phase="execution_lost", reason=reason)
    await fixture.service._claim_runtime.write_launch_claim(claim)
    recovery = AsyncMock(return_value=NodeDebugClaimRecoveryDecision("execution_lost", reason))
    connect = AsyncMock()
    monkeypatch.setattr(fixture.service._lifecycle, "_recover_run", recovery)
    monkeypatch.setattr(NodeDebugPluginRuntime, "connect", connect)
    monkeypatch.setattr(fixture.service, "resolve_node_debugger_binding", AsyncMock(
        return_value=NodeDebugDebuggerContributionDTO(
            **binding.model_dump(), label="Node Inspector", configuration_schema={}, capabilities=[],
        ),
    ))

    with pytest.raises(RuntimeError, match="结果未知，结清前拒绝启动新实例"):
        await fixture.service.start(
            session_id=fixture.session_id, thread_id=fixture.thread_id,
            path="entry.mjs", args=[], breakpoints=[],
            gateway_id=binding.gateway_id, request_id="request_unrecoverable",
        )

    persisted = fixture.store.read_launch_claim(fixture.session_id, fixture.thread_id)
    assert persisted is not None and persisted.phase == "execution_lost"
    assert persisted.run_id == claim.run_id
    assert persisted.process_instance_id == claim.process_instance_id
    assert persisted.reconcile_reason == reason
    assert not fixture.service._runtimes
    assert recovery.await_count == (0 if already_lost else 1)
    connect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_status", ["execution_lost", "exited", "failed"])
async def test_start_cannot_replace_a_disconnected_runtime_with_unknown_target(
    debug_launch_context: DebugLaunchContext,
    monkeypatch: pytest.MonkeyPatch,
    previous_status: Literal["execution_lost", "exited", "failed"],
) -> None:
    fixture = debug_launch_context
    binding = node_debug_binding_snapshot().model_copy(
        update={"workspace_id": fixture.workspace.workspace_id}
    )
    owner = (fixture.session_id, fixture.thread_id)
    runtime = NodeDebugRuntime(
        session_id=owner[0], thread_id=owner[1], configuration_id=None,
        debugger_binding=binding, workspace_root=fixture.workspace.workspace_root,
        script_path=fixture.workspace.workspace_root / "entry.mjs", relative_script_path="entry.mjs",
        status=previous_status, target_exited=previous_status != "execution_lost",
    )
    stop = AsyncMock(side_effect=ConnectionError("原控制通道已断开"))
    status = AsyncMock(side_effect=ConnectionError("无法核实原目标"))
    runtime.plugin_runtime = SimpleNamespace(stop=stop, status=status)  # type: ignore[assignment]
    fixture.service._runtimes[owner] = runtime
    connect = AsyncMock()
    monkeypatch.setattr(NodeDebugPluginRuntime, "connect", connect)
    monkeypatch.setattr(fixture.service, "resolve_node_debugger_binding", AsyncMock(
        return_value=NodeDebugDebuggerContributionDTO(
            **binding.model_dump(), label="Node Inspector", configuration_schema={}, capabilities=[],
        ),
    ))
    try:
        with pytest.raises(RuntimeError, match="旧调试实例无法核实终态"):
            await fixture.service.start(
                session_id=owner[0], thread_id=owner[1], path="entry.mjs",
                args=[], breakpoints=[], gateway_id=binding.gateway_id,
                request_id="request_disconnected",
            )
        assert fixture.service._runtimes[owner] is runtime
        assert runtime.status == "reconcile_required"
        assert runtime.target_exited == (previous_status != "execution_lost")
        stop.assert_awaited_once()
        status.assert_awaited_once()
        connect.assert_not_awaited()
        assert fixture.store.read_launch_claim(*owner) is None
    finally:
        fixture.service._runtimes.pop(owner)


@pytest.mark.asyncio
async def test_plugin_stop_rejection_keeps_run_claim_and_lease_until_exit_is_confirmed(
    debug_launch_context: DebugLaunchContext,
) -> None:
    fixture = debug_launch_context
    binding = node_debug_binding_snapshot().model_copy(
        update={"workspace_id": fixture.workspace.workspace_id}
    )
    claim = new_launch_claim(
        session_id=fixture.session_id,
        thread_id=fixture.thread_id,
        run_id="run_stop_rejection",
        configuration_id=None,
        debugger_binding=binding,
        script_path="entry.mjs",
        args=[],
        node_executable="node",
        working_directory="",
        launch_profile_name=None,
        breakpoints=[],
    )
    claim = claim_running(claim_with_target_pid(claim, pid=43210))
    fixture.store.write_launch_claim(claim)
    runtime = NodeDebugRuntime(
        session_id=fixture.session_id,
        thread_id=fixture.thread_id,
        configuration_id=None,
        debugger_binding=binding,
        workspace_root=fixture.workspace.workspace_root,
        script_path=fixture.workspace.workspace_root / "entry.mjs",
        relative_script_path="entry.mjs",
        status="running",
    )
    runtime.run_id = claim.run_id
    runtime.process_instance_id = claim.process_instance_id

    class DebugPluginRun:
        rejection: RuntimeError | None = RuntimeError("原 Debug run 当前不存在")

        async def stop(self) -> dict[str, object]:
            if self.rejection is not None:
                raise self.rejection
            return {"run_id": claim.run_id, "process_instance_id": claim.process_instance_id, "status": "exited", "exit_code": 0}

        async def close(self) -> None:
            return None

    plugin = DebugPluginRun()
    runtime.plugin_runtime = plugin  # type: ignore[assignment]
    owner = (fixture.session_id, fixture.thread_id)
    fixture.service._runtimes[owner] = runtime
    identity = NodeDebugProcessLeaseIdentity.for_process_instance(
        session_id=claim.session_id,
        thread_id=claim.thread_id,
        process_instance_id=claim.process_instance_id,
    )
    leases = fixture.service._external_resource_leases
    leases.register_external(
        resource_id=identity.resource_id,
        kind="node_debug_process",
        lifetime_scope="session",
    )
    leases.acquire(
        resource_id=identity.resource_id,
        turn_stream_id=identity.holder_id,
        lease_id=identity.lease_id,
        operation_id=identity.operation_id,
    )

    with pytest.raises(RuntimeError, match="原 Debug run 当前不存在"):
        await fixture.service._lifecycle.stop_runtime(runtime)
    persisted = fixture.store.read_launch_claim(*owner)
    lease = leases.get_lease(identity.lease_id)
    assert persisted is not None and persisted.phase == "stopping"
    assert lease is not None and lease.status == "active"
    assert runtime.status == "stopping"

    plugin.rejection = None
    assert await fixture.service._lifecycle.stop_runtime(runtime) == "stopped"
    settled = fixture.store.read_launch_claim(*owner)
    lease = leases.get_lease(identity.lease_id)
    assert settled is not None and settled.phase == "settled"
    assert lease is not None and lease.status == "settled"
    runtime.status = "exited"
    fixture.service._runtimes.pop(owner)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claim_phase,same_run,expected,final_claim_phase",
    [
        ("settled", True, "stopped", "settled"),
        ("running", True, "reconcile_required", "stopping"),
        ("settled", False, "reconcile_required", "settled"),
    ],
)
async def test_pluginless_stop_reuses_only_matching_settled_run_claim(
    debug_launch_context: DebugLaunchContext,
    claim_phase: Literal["settled", "running"],
    same_run: bool,
    expected: Literal["stopped", "reconcile_required"],
    final_claim_phase: Literal["settled", "stopping"],
) -> None:
    fixture = debug_launch_context
    binding = node_debug_binding_snapshot().model_copy(
        update={"workspace_id": fixture.workspace.workspace_id}
    )
    claim = claim_running(claim_with_target_pid(new_launch_claim(
        session_id=fixture.session_id,
        thread_id=fixture.thread_id,
        run_id="run_repeat_stop",
        configuration_id=None,
        debugger_binding=binding,
        script_path="entry.mjs",
        args=[],
        node_executable="node",
        working_directory="",
        launch_profile_name=None,
        breakpoints=[],
    ), pid=43210))
    if claim_phase == "settled":
        claim = claim_marked(claim, phase="settled")
    fixture.store.write_launch_claim(claim)
    runtime = NodeDebugRuntime(
        session_id=fixture.session_id,
        thread_id=fixture.thread_id,
        configuration_id=None,
        debugger_binding=binding,
        workspace_root=fixture.workspace.workspace_root,
        script_path=fixture.workspace.workspace_root / "entry.mjs",
        relative_script_path="entry.mjs",
        status="stopping",
    )
    runtime.run_id = claim.run_id
    runtime.process_instance_id = (
        claim.process_instance_id if same_run else "node-debug-proc_other_run"
    )
    owner = (fixture.session_id, fixture.thread_id)
    fixture.service._runtimes[owner] = runtime
    try:
        assert await fixture.service._lifecycle.stop_runtime(runtime) == expected
        persisted = fixture.store.read_launch_claim(*owner)
        assert persisted is not None and persisted.phase == final_claim_phase
        assert persisted.run_id == claim.run_id
        if expected == "reconcile_required":
            assert runtime.status == "reconcile_required"
    finally:
        fixture.service._runtimes.pop(owner)


@pytest.mark.asyncio
async def test_python_restart_preflight_preserves_original_run_and_portable_configuration(
    debug_launch_context: DebugLaunchContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = debug_launch_context
    root = fixture.workspace.workspace_root
    script = root / "main.py"
    script.write_text("print(42)\n")
    service = fixture.service
    saved = service.create_workspace_configuration(NodeDebugConfigurationDraftRequest(
        name="Python", script_path=script.name,
    ))
    copied = service.copy_workspace_configuration(saved.configuration_id, "另一个 Python")
    assert copied.script_path == script.name and copied.launch_profile_name is None
    with pytest.raises(ValueError, match="不支持目标文件"):
        service.create_workspace_configuration(NodeDebugConfigurationDraftRequest(
            name="冲突配置", script_path=script.name, launch_profile_name="node-default",
        ))
    binding = node_debug_binding_snapshot().model_copy(update={
        "workspace_id": fixture.workspace.workspace_id, "type": "debugpy",
    })
    owner = (fixture.session_id, fixture.thread_id)
    runtime = NodeDebugRuntime(
        session_id=owner[0], thread_id=owner[1], configuration_id=None, debugger_binding=binding,
        workspace_root=root, script_path=script, relative_script_path=script.name, status="paused",
        launch_profile_name="python-default",
    )
    service._runtimes[owner] = runtime
    current = service._get_typed_debug_runtime_config()
    invalid = replace(current, python=replace(current.python, executable="missing env/bin/python"))
    resolver = AsyncMock(return_value=NodeDebugDebuggerContributionDTO(
        **binding.model_dump(), label="Python", configuration_schema={},
    ))
    stop = AsyncMock()
    monkeypatch.setattr(service, "resolve_node_debugger_binding", resolver)
    monkeypatch.setattr(service._lifecycle, "stop_runtime", stop)
    try:
        for snapshots, message in [([invalid], "python.executable"), ([current, invalid], "启动期间已变化")]:
            values = iter(snapshots)
            monkeypatch.setattr(service, "_get_typed_debug_runtime_config", values.__next__)
            with pytest.raises((ValueError, RuntimeError), match=message):
                await service.restart(
                    owner[0], thread_id=owner[1], expected_run_id=runtime.run_id,
                    gateway_id=binding.gateway_id, request_id="request-python-restart",
                )
            assert resolver.await_args.kwargs["debugger_type"] == "debugpy"
            assert resolver.await_args.kwargs["registration_id"] == binding.registration_id
            stop.assert_not_awaited()
            assert service._runtimes[owner] is runtime and runtime.status == "paused"
            assert fixture.cold_service().get_workspace_configuration(saved.configuration_id) == saved
    finally:
        service._runtimes.pop(owner)
