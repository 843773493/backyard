"""通过原执行资格、Gateway 和两段真实回环 HTTP 核对受管 MCP 身份。"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager, closing
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope
from backyard_plugin_sdk.mcp import (
    mcp_execution_release,
    require_mcp_invocation,
    verify_mcp_gateway_request,
)
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)
from fastapi import FastAPI, Request
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from sse_starlette.sse import AppStatus

from app.core.gateway_credentials import get_gateway_local_token
from app.core.trace_middleware import TraceMiddleware
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.identity.tool_call_identity import software_tool_operation_id
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.runtime.service_plugins.runtime import PluginServiceEndpoint
from app.gateway.server.service_plugin_proxy import register_service_plugin_proxy
from app.services.infrastructure.events.event_channel_service import EventChannelService
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.mcp import McpCatalogOwner
from app.services.infrastructure.mcp.extension_catalog import (
    ExtensionTargetResolutionError,
)
from app.services.infrastructure.mcp.invocation import (
    McpResourceUse,
    extension_execution_scope,
)
from tests.support.gateway_managed_backends import ProcessProbe, backend_graph
from tests.support.mcp.http_endpoint import serve_http_app
from tests.support.resource_owners.lease_storage import read_lease_snapshot


@pytest.fixture
async def managed_mcp(tmp_path, monkeypatch):
    monkeypatch.setattr(AppStatus, "should_exit", False)
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BACKYARD_PLUGIN_GATEWAY_PID", str(os.getpid()))
    monkeypatch.setenv("BACKYARD_RUNTIME_CONTROL_TOKEN", "private-plugin")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace_id = load_or_create_workspace_id(root)
    gateway_id = "gateway_00000000000040008000000000000001"
    monkeypatch.setenv("BACKYARD_GATEWAY_ID", gateway_id)
    state = SimpleNamespace(calls=[], releases=[], entered=asyncio.Event(), resume=asyncio.Event(),
                            cancelled=asyncio.Event())
    server = Server("managed-probe")

    @server.list_tools()
    async def tools():
        return [types.Tool(name="probe", inputSchema={"type": "object"})]

    async def call(request):
        invocation = require_mcp_invocation(request.params.meta)
        state.calls.append(invocation)
        if request.params.arguments.get("wait"):
            state.entered.set()
            try:
                await state.resume.wait()
            except asyncio.CancelledError:
                state.cancelled.set()
                raise
        return types.ServerResult(types.CallToolResult(content=[types.TextContent(type="text", text=invocation.execution_id)]))

    async def ping(request):
        state.releases.append(mcp_execution_release(request.params.meta))
        return types.ServerResult(types.EmptyResult())

    server.request_handlers[types.CallToolRequest] = call
    server.request_handlers[types.PingRequest] = ping
    manager = StreamableHTTPSessionManager(server)

    @asynccontextmanager
    async def lifespan(_):
        async with manager.run():
            yield

    async def receive_mcp(scope, receive, send):
        await verify_mcp_gateway_request(Request(scope, receive))
        await manager.handle_request(scope, receive, send)

    plugin = FastAPI(lifespan=lifespan)
    plugin.mount("/services/mcp", receive_mcp)
    gateway = FastAPI()
    gateway.add_middleware(TraceMiddleware, component="gateway")
    register_service_plugin_proxy(gateway, {})
    service = {"package_id": "backyard.cua-driver", "package_version": "1.0.0", "plugin_id": "desktop",
               "service_id": "mcp", "gateway_id": gateway_id}
    with closing(GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json", gateway_id=gateway_id)) as registry:
        gateway.state.registry = registry
        target = WorkspaceTarget(gateway_id=gateway_id, workspace_id=workspace_id, name="test", root_path=str(root),
                                 backend_url="http://127.0.0.1:1", connection_kind="local", managed=True)
        registry.upsert(target, activate=False)
        state.process = ProcessProbe(pid=os.getpid())
        graph = backend_graph((target,), backend_url=target.backend_url, process=state.process)
        graph.publish(registry)
        monkeypatch.setenv("BACKYARD_BACKEND_GENERATION", graph.owner.contract.generation)
        async with (serve_http_app(plugin) as url, httpx.AsyncClient(trust_env=False) as client,
                    serve_http_app(gateway) as gateway_url):
            state.client = client
            state.plugin = url + "/services/mcp/"
            state.proxy = gateway_url + "/api/gateway/service-plugins/backyard.cua-driver/desktop/services/mcp/?package_version=1.0.0"
            state.headers = {"X-Local-Token": get_gateway_local_token(), "X-Backyard-Workspace-Id": workspace_id,
                             "X-Backyard-Backend-Generation": graph.owner.contract.generation}
            endpoint = PluginServiceEndpoint(state.plugin, "private-plugin", asyncio.Event(), "original", "a" * 64)
            gateway.state.service_plugins = SimpleNamespace(client=client, service_endpoint=Mock(return_value=endpoint))
            monkeypatch.setenv("BACKYARD_GATEWAY_URL", gateway_url)
            config = Mock()
            config.get_plugin_tool_ui.return_value = None
            state.owner = McpCatalogOwner(
                raw_config={"supervision": {"sealed_call_timeout_seconds": 10},
                            "servers": {"test": {"enabled": True, "transport": "plugin", "service": service}}},
                workspace_root=root, event_service=EventChannelService(), config_service=config,
                leases=ExternalResourceLeaseLedger(state_path=tmp_path / "resources.sqlite"),
            )
            await asyncio.wait_for(state.owner.start(), 10)
            try:
                yield state
            finally:
                state.resume.set()
                await state.owner.shutdown()


async def test_managed_mcp_dispatch_and_late_release(managed_mcp, tmp_path):
    case = managed_mcp
    handles = case.owner.execution_handles
    binding = case.owner.binding_snapshot()
    name = "mcp__test__probe"
    target = binding.resolve(name)
    scopes = {key: LifetimeScope(key) for key in ("first", "fork", "next")}

    async def invoke(execution_id, model, *, wait=False):
        thread = "child" if execution_id == "fork" else "main"
        with handles.reserve_model_call(binding, session_id="session", thread_id=thread, execution_id=execution_id,
                                        execution_scope=scopes[execution_id], model_call_id=model) as retain:
            retain([{"name": "invoke_extension_tool", "id": "probe", "args": {"tool_name": name}}])
        operation = software_tool_operation_id("mcp_call", "session", thread, model, "probe")
        use = McpResourceUse(operation, operation, "session", thread, model)
        token = set_current_request_id("request-" + model)
        try:
            with handles.execution_target(target, use) as execution, extension_execution_scope(execution):
                execution.started = True
                result = await execution.tool.ainvoke({"type": "tool_call", "id": model, "name": name, "args": {"wait": wait}})
                assert result.content[0]["text"] == execution_id
        finally:
            reset_current_request_id(token)

    with pytest.raises(ExtensionTargetResolutionError):
        await case.owner.get_tools()[0].ainvoke({"type": "tool_call", "id": "forged", "name": name, "args": {}})
    first = asyncio.create_task(invoke("first", "m1", wait=True))
    await asyncio.wait_for(case.entered.wait(), 5)
    await invoke("fork", "m2")
    assert not first.done()
    case.resume.set()
    await first
    await invoke("first", "m3")
    await invoke("next", "m4")
    await scopes["first"].close()
    assert case.releases == [case.calls[0]]
    await invoke("next", "m5")
    case.entered.clear()
    case.resume.clear()
    waiting = asyncio.create_task(invoke("fork", "m6", wait=True))
    await asyncio.wait_for(case.entered.wait(), 5)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await asyncio.wait_for(case.cancelled.wait(), 5)
    await scopes["next"].close()
    await scopes["fork"].close()
    assert [c.execution_id for c in case.releases] == ["first", "next", "fork"]
    assert [(c.thread_id, c.request_id) for c in case.calls] == [
        ("main", "request-m1"), ("child", "request-m2"), ("main", "request-m3"),
        ("main", "request-m4"), ("main", "request-m5"), ("child", "request-m6"),
    ]

    # 保留原 execution，等待实际资格计时器交回释放；后续模型轮次不能重新发放。
    expiring = scopes["expired"] = LifetimeScope("expired")
    try:
        await invoke("expired", "m7")
        async with asyncio.timeout(15):
            while len(case.releases) < 4:
                await asyncio.sleep(0.05)
        assert case.releases[-1] == case.calls[-1]
        with pytest.raises(ExtensionTargetResolutionError, match="资格已失效"):
            await invoke("expired", "m8")
    finally:
        await expiring.close()
    assert len(case.calls) == 7 and len(case.releases) == 4
    leases = read_lease_snapshot(tmp_path / "resources.sqlite")["leases"]
    executions = [lease for lease in leases if lease["lease_id"].startswith("mcp-execution:")]
    assert len(executions) == 4 and all(lease["status"] == "released" for lease in executions)
    invocations = [lease for lease in leases if lease["lease_id"].startswith("mcp-invocation:")]
    assert len(invocations) == len(case.calls)
    assert {lease["operation_id"] for lease in invocations} == {call.operation_id for call in case.calls}
    assert not [lease["operation_id"] for lease in leases if lease["lease_id"].startswith("mcp-prepared:")]


async def test_managed_mcp_rejects_direct_and_forged_requests(managed_mcp, monkeypatch):
    case = managed_mcp
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "probe", "_meta": {}}}
    response = await case.client.post(case.proxy, json=message, headers=case.headers)
    assert response.status_code == 422
    with monkeypatch.context() as invalid_sender:
        invalid_sender.setattr(case.process, "pid", os.getppid())
        response = await case.client.post(case.proxy, json=message, headers=case.headers)
        assert response.status_code == 403
        invalid_sender.setenv("BACKYARD_PLUGIN_GATEWAY_PID", str(os.getppid()))
        response = await case.client.post(case.plugin, json=message, headers={"X-Local-Token": "private-plugin"})
        assert response.status_code == 403
    assert not case.calls
