"""真实导航 worker 通过 Gateway 核验持久 Debug claim 后才隔离会话。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from websockets.asyncio.server import ServerConnection, serve

from app.container import AppContainer
from app.core.identifier import create_prefixed_id
from app.core.trace_middleware import TraceMiddleware
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.runtime.service_plugins.runtime import GatewayPluginRuntime, PluginServiceEndpoint
from app.gateway.server import service_plugin_proxy
from app.schemas.gateway.service_plugin import PluginDebuggerContribution
from app.schemas.internal_v2.node_debug import (
    NodeDebugBindingSnapshotDTO,
)
from app.schemas.internal_v2.session import SessionCreateRequest
from app.services.infrastructure.gateway_client_common import GatewayTransportConnection
from app.services.infrastructure.node_debug.process.launch_claim import (
    claim_running,
    claim_with_target_pid,
    new_launch_claim,
)
from app.services.infrastructure.node_debug.session.session_store import (
    NodeDebugSessionStore,
)
from tests.integration.backend.sessions.navigation.test_delete_settlement_errors import (
    _receipt,
    _settlement,
)
from tests.integration.backend.sessions.navigation.test_public_errors import (
    navigation_api as navigation_api,  # noqa: PLC0414
)
from tests.integration.backend.sessions.navigation.test_public_errors import (
    startup_container as startup_container,  # noqa: PLC0414
)
from tests.support.node_debug_dependencies import node_debug_binding_snapshot
from tests.support.ports import integration_ports_for_file


@dataclass
class PluginProbe:
    binding: NodeDebugBindingSnapshotDTO
    available: bool = False
    process_instance_id: str = "another-instance"
    running: bool = False
    stop_confirmed: bool = True
    requests: list[tuple[str, str, str, str]] = field(default_factory=list)

    async def respond(self, socket: ServerConnection) -> None:
        assert socket.request is not None and socket.request.path == "/debug-runtime"
        trace_id = socket.request.headers["X-Request-ID"]
        async for raw in socket:
            frame = json.loads(raw)
            operation = frame["operation"]
            self.requests.append((trace_id, frame["request_id"], frame["run_id"], operation))
            assert operation in {"status", "stop"}, "删除排空不应发送 Inspector 命令"
            process_instance_id = self.process_instance_id
            status = "running" if self.running else "exited"
            if operation == "stop":
                if self.stop_confirmed:
                    self.running = False
                else:
                    process_instance_id = "another-instance"
                status = "exited"
            await socket.send(json.dumps({
                "version": 1, "type": "response", "request_id": frame["request_id"],
                "operation_id": frame["operation_id"], "run_id": frame["run_id"], "ok": True,
                "result": {"run_id": frame["run_id"], "process_instance_id": process_instance_id,
                           "status": status, "exit_code": 0 if status == "exited" else None},
            }))


@pytest.fixture
async def debug_gateway(
    navigation_api: tuple[AppContainer, httpx.AsyncClient, str],
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[PluginProbe]:
    container, _, _ = navigation_api
    binding = node_debug_binding_snapshot().model_copy(update={
        "workspace_id": container.workspace_id, "gateway_id": create_prefixed_id("gateway"),
    })
    probe = PluginProbe(binding)
    registry = Mock(spec=GatewayWorkspaceRegistry, gateway_id=binding.gateway_id)
    registry.resolve.return_value = SimpleNamespace(connection_kind="local")
    debugger = PluginDebuggerContribution(
        type=binding.type, label="Node Inspector", configuration_schema={},
        service_id=binding.service_id, dap_version=binding.dap_version,
    )
    key = (binding.package_id, binding.plugin_id, binding.workspace_id)
    slot = SimpleNamespace(
        revision=binding.declaration_revision,
        declaration=SimpleNamespace(contributes=SimpleNamespace(debuggers=[debugger])),
        receipt=SimpleNamespace(extension_contract_version=1),
    )
    ports = integration_ports_for_file(Path(request.node.path))
    gateway_port, plugin_port = ports.port("gateway"), ports.port("debug-plugin")
    retired = asyncio.Event()

    def ready_slot(target, instance_id):
        assert (target.package_id, target.plugin_id, target.workspace_id) == key
        assert target.package_version == binding.package_version
        assert instance_id == binding.instance_id
        if not probe.available:
            raise LookupError("原调试插件暂不可连接")
        return slot

    def service_endpoint(selected_slot, service_id, *, websocket):
        assert selected_slot is slot and (service_id, websocket) == (binding.service_id, True)
        return PluginServiceEndpoint(
            url=f"{slot.base_url}/services/dap", token="test-token", stopped=retired,
            instance_id=binding.instance_id, package_digest=binding.package_digest,
        )

    slot.base_url = f"http://127.0.0.1:{plugin_port}"
    runtime = Mock(spec=GatewayPluginRuntime, gateway_id=binding.gateway_id)
    runtime._ready_slot.side_effect = ready_slot
    runtime._service_endpoint.side_effect = service_endpoint
    runtime.debug_control_endpoint.side_effect = lambda target, instance: GatewayPluginRuntime.debug_control_endpoint(
        runtime, target, instance,
    )

    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    service_plugin_proxy.register_service_plugin_proxy(app, {})
    app.state.registry = registry
    app.state.service_plugins = runtime
    monkeypatch.setattr(container.node_debug_service, "_gateway_connection", GatewayTransportConnection(
        gateway_url=f"http://127.0.0.1:{gateway_port}", timeout_seconds=3,
    ))
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=gateway_port, log_level="error", log_config=None,
        lifespan="off", access_log=False, timeout_graceful_shutdown=3,
    ))
    async with serve(probe.respond, "127.0.0.1", plugin_port, close_timeout=3):
        task = asyncio.create_task(server.serve())
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                    await asyncio.sleep(0.01)
            yield probe
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=6)


@pytest.mark.parametrize("original_run_active", [False, True], ids=["exited", "running-without-script"])
async def test_delete_reconciles_original_debug_claim_without_attaching_inspector(
    navigation_api: tuple[AppContainer, httpx.AsyncClient, str], debug_gateway: PluginProbe,
    original_run_active: bool,
) -> None:
    container, client, _ = navigation_api
    catalog = container.session_catalog_service
    resolver = catalog.path_resolver
    service = container.node_debug_service
    session = await container.session_service.create(SessionCreateRequest(title="后台删除旧 Debug run"))
    owner = session.session_id, resolver.main_thread_id(session.session_id)
    source = resolver.resolve_session_node(owner[0])
    script = container.workspace_root / "debug-delete.mjs"
    script.write_text("console.log(1);\n", encoding="utf-8")
    claim = new_launch_claim(
        session_id=owner[0], thread_id=owner[1], run_id=create_prefixed_id("op"),
        configuration_id=None, debugger_binding=debug_gateway.binding,
        script_path=script.name, args=[], node_executable="node", working_directory="",
        launch_profile_name=None, breakpoints=[],
    )
    # 只保留上一次后端持久化的 claim，不向当前后端注入在册 runtime。
    claim = claim_running(claim_with_target_pid(claim, pid=4242))
    await service._claim_runtime.write_launch_claim(claim)
    claim_path, = source.rglob(NodeDebugSessionStore.LAUNCH_CLAIM_FILE_NAME)
    original_claim = claim_path.read_bytes()
    assert not service._runtimes
    operation_id = create_prefixed_id("op")
    target = resolver.sessions_root / ".deleting" / operation_id / owner[0]
    enqueue_request_id = "debug-delete-enqueue"
    accepted = await client.post("/api/v1/session-catalog/operations:enqueue", headers={
        "X-Request-ID": enqueue_request_id,
    }, json={"intents": [{
        "client_operation_id": operation_id, "client_sequence": 1, "kind": "delete_session",
        "target_node_id": owner[0], "base_catalog_revision": resolver.revision,
    }]})
    assert accepted.status_code == 202 and accepted.headers["X-Request-ID"] == enqueue_request_id
    failed = await _settlement(client, operation_id, "repair_required")
    assert failed.state == "committed" and not debug_gateway.requests
    assert claim_path.read_bytes() == original_claim and not target.exists()
    assert resolver.catalog_store.get_subtree_delete_record(operation_id).drained_session_ids == ()

    # 恢复原路由，但另一进程给出的退出状态不能拿来结清本次删除。
    await catalog.operations.stop()
    debug_gateway.available = True
    await catalog.operations.start()
    failed = await _receipt(client, operation_id)
    assert failed.settlement == "repair_required" and failed.state == "committed" and not target.exists()
    lost_claim = type(claim).model_validate_json(claim_path.read_bytes())
    assert lost_claim.phase == "execution_lost" and lost_claim.process_instance_id == claim.process_instance_id
    assert "不匹配" in lost_claim.reconcile_reason
    assert len(debug_gateway.requests) == 1

    # 仍使用同一已提交删除；只有原进程实例的权威退出回执才解开阻断。
    await catalog.operations.stop()
    debug_gateway.process_instance_id = claim.process_instance_id
    if original_run_active:
        script.unlink()
        debug_gateway.running = True
        debug_gateway.stop_confirmed = False
        # start 等启动恢复结束；同样的公开错误不会让回执 revision 递增。
        await catalog.operations.start()
        failed = await _receipt(client, operation_id)
        assert failed.settlement == "repair_required"
        assert claim_path.is_file() and not target.exists() and not service._runtimes
        assert type(claim).model_validate_json(claim_path.read_bytes()) == lost_claim
        assert [entry[3] for entry in debug_gateway.requests] == ["status", "status", "stop", "status"]
        await catalog.operations.stop()
        debug_gateway.stop_confirmed = True

    await catalog.operations.start()
    settled = await _settlement(client, operation_id, "settled")
    assert settled.receipt_revision > failed.receipt_revision
    assert not source.exists() and (target / "session.json").is_file()
    record = resolver.catalog_store.get_subtree_delete_record(operation_id)
    assert record.state == "completed" and record.drained_session_ids == (owner[0],)
    final_path, = target.rglob(NodeDebugSessionStore.LAUNCH_CLAIM_FILE_NAME)
    final_claim = type(claim).model_validate_json(final_path.read_bytes())
    assert final_claim.phase == "settled" and final_claim.process_instance_id == claim.process_instance_id
    assert not debug_gateway.running and not service._runtimes
    expected_operations = ["status", "status"]
    if original_run_active:
        expected_operations += ["stop", "status", "status", "stop"]
    assert [entry[3] for entry in debug_gateway.requests] == expected_operations
    for handshake_id, frame_id, run_id, _ in debug_gateway.requests:
        assert handshake_id and handshake_id == frame_id != enqueue_request_id
        assert run_id == claim.run_id
    assert debug_gateway.requests[0][0] != debug_gateway.requests[1][0]
