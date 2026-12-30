"""精确插件业务代理的失败归属与零重放。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import ANY, AsyncMock, Mock

import httpx
import pytest
from backyard_plugin_sdk.management import PluginServiceDescriptor
from fastapi import FastAPI, HTTPException, Request, Response
from httpx import ASGITransport
from pydantic import Secret

from app.core.trace_middleware import TraceMiddleware
from app.gateway.auth import GatewayAuthContext, verify_gateway_access
from app.gateway.federation import FEDERATION_PROTOCOL_VERSION, RemoteGatewayConnection
from app.gateway.main import gateway_http_exception_handler
from app.gateway.plugins.packages import PluginPackageStore
from app.gateway.plugins.workspaces import WorkspacePluginBindings
from app.gateway.proxy_upstream import HOP_BY_HOP_HEADERS, UpstreamResponseBody
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.runtime.managed_backend import ManagedBackendUnavailableError
from app.gateway.runtime.process_lifecycle import AdoptedManagedProcess, ManagedProcess
from app.gateway.runtime.service_plugins.runtime import (
    GatewayPluginRuntime,
    PluginSlot,
)
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.gateway.secrets.vault import SecretVault
from app.gateway.server import service_plugins as management_plugins
from app.gateway.server.developer_tools_proxy_policy import (
    DEVELOPER_TOOLS_PROXY_POLICIES,
)
from app.gateway.server.service_plugin_proxy import (
    _ServiceResponse,
    _ServiceRoute,
    register_service_plugin_proxy,
)
from app.protocol.event_stream import encode_event
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from app.schemas.gateway.plugin_installation import (
    FrozenPluginInstallArtifact,
    InstallPluginRequest,
    PluginInstallOperationDTO,
)
from app.schemas.gateway.plugin_private_inputs import PluginPrivateInputWriteRequest
from app.schemas.gateway.service_plugin import (
    PluginBinding,
    PluginInstanceStatus,
    PluginSlotStatusDTO,
    WorkspacePluginActivityRequest,
    WorkspacePluginRefreshRequest,
)
from app.schemas.gateway.service_plugin_workspace import WorkspacePluginSnapshot
from configs.plugin_parameters import PluginPrivateInputReference


@pytest.fixture
async def plugin_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[FastAPI, list[httpx.Request]]]:
    calls: list[httpx.Request] = []
    stopped = asyncio.Event()
    mode = getattr(request, "param", "disconnect")

    async def fail(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if mode != "disconnect":
            stopped.set()
        if mode == "unexpected":
            raise ExceptionGroup("传输与未知业务错误", [
                httpx.ConnectError("具名插件连接已退出", request=request), ValueError("业务错误不能归为断网"),
            ])
        raise httpx.ConnectError("具名插件连接已退出", request=request)

    async with AsyncExitStack() as lifetime:
        skill_sources = GatewaySkillSourceOwner(gateway_id="gateway_" + "a" * 32, skills_root=tmp_path / "skills")
        await skill_sources.start()
        lifetime.push_async_callback(skill_sources.close)
        owner = GatewayPluginRuntime(secret_vault=SecretVault(tmp_path / "secrets", gateway_id="gateway_" + "a" * 32), home=tmp_path, gateway_id="gateway_" + "a" * 32,
            packages=PluginPackageStore(tmp_path / "packages"), settings=dict, workspace_root=lambda _: tmp_path,
            skill_sources=skill_sources)
        lifetime.push_async_callback(owner.close)
        await owner.client.aclose()
        owner.client = httpx.AsyncClient(transport=httpx.MockTransport(fail))
        instance_id = "original"
        response = PluginInstanceStatus(gateway_id=owner.gateway_id, package_id="probe.tools", package_version="1.0.0",
            plugin_id="probe", instance_scope="gateway", workspace_id=None, instance_id=instance_id,
            process_id=1, management_protocol_version=1, extension_contract_version=1,
            status="ready", capabilities=["status", "shutdown", "observation"],
            services=[PluginServiceDescriptor(service_id="echo", service_type="hook", protocol="http")])
        binding = PluginBinding(package_id="probe.tools", plugin_id="probe", package_version="1.0.0", enabled=True)
        slot = PluginSlot(binding, "test-revision", None, owner.gateway_id, package_digest="a" * 64,
            state="ready", receipt=response, base_url="http://127.0.0.1:49152", token="private")
        owner.slots[owner.key(binding)] = slot
        app = FastAPI()
        app.add_middleware(TraceMiddleware)
        app.add_exception_handler(HTTPException, gateway_http_exception_handler)
        register_service_plugin_proxy(app, {})
        app.state.service_plugins = owner
        app.state.registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json", gateway_id=owner.gateway_id)
        app.dependency_overrides[verify_gateway_access] = lambda: GatewayAuthContext(kind="local")
        yield app, calls


@pytest.mark.parametrize("plugin_proxy", ["disconnect", "disconnect-and-retire"], indirect=True)
async def test_service_connect_failure_is_attributed_without_replay(
    plugin_proxy: tuple[FastAPI, list[httpx.Request]], caplog: pytest.LogCaptureFixture,
) -> None:
    app, calls = plugin_proxy
    caplog.set_level(logging.ERROR)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/gateway/service-plugins/probe.tools/probe/instances/original/services/echo/write?package_version=1.0.0",
            json={"value": 1}, headers={"X-Request-ID": "plugin-original-request"})
    assert response.status_code == 502
    assert response.headers["X-Request-ID"] == response.json()["request_id"] == "plugin-original-request"
    assert "instance_id=original" in response.json()["detail"]
    assert len(calls) == 1
    assert calls[0].headers["X-Request-ID"] == "plugin-original-request"
    assert calls[0].headers["X-Local-Token"] == "private"
    assert "具名插件连接已退出" in caplog.text


@pytest.mark.parametrize("plugin_proxy", ["unexpected"], indirect=True)
async def test_service_unexpected_group_is_not_hidden_as_connection_failure(
    plugin_proxy: tuple[FastAPI, list[httpx.Request]], caplog: pytest.LogCaptureFixture,
) -> None:
    app, calls = plugin_proxy
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/gateway/service-plugins/probe.tools/probe/instances/original/services/echo/read?package_version=1.0.0")
    assert response.status_code == 500
    assert "业务错误不能归为断网" in caplog.text
    assert len(calls) == 1


@pytest.mark.parametrize("final_state", ["ready", "failed", "cancelled"])
async def test_terminal_resource_subscription_waits_for_the_original_runtime(
    plugin_proxy: tuple[FastAPI, list[httpx.Request]], monkeypatch: pytest.MonkeyPatch,
    final_state: str,
) -> None:
    app, calls = plugin_proxy
    owner = app.state.service_plugins
    registry = app.state.registry
    app.state.plugin_service_proxy_policies = DEVELOPER_TOOLS_PROXY_POLICIES
    workspace_id = "12345678-1234-5678-1234-567812345678"
    registry.upsert(WorkspaceTarget(gateway_id=owner.gateway_id, workspace_id=workspace_id,
        name="test", root_path="/workspace", backend_url="http://127.0.0.1:1", connection_kind="local"), activate=False)
    monkeypatch.setattr(owner, "service_endpoint", GatewayPluginRuntime.service_endpoint.__get__(owner))
    binding = PluginBinding(package_id="backyard.developer-tools", plugin_id="terminal",
                            workspace_id=workspace_id, package_version="1.0.0", enabled=True)
    key = owner.key(binding)
    initial_frame = encode_event("terminals_changed", {"resource_ids": None})

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, headers={"content-type": "application/x-ndjson"}, content=initial_frame)

    def observe_wait() -> asyncio.Event:
        waiting = asyncio.Event()
        wait = owner.changed.wait

        async def wait_until_published() -> None:
            waiting.set()
            await wait()

        monkeypatch.setattr(owner.changed, "wait", wait_until_published)
        return waiting

    await owner.client.aclose()
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client,
        httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        owner.client = upstream_client
        absent = observe_wait()
        pending = asyncio.create_task(client.get(
            "/api/gateway/service-plugins/backyard.developer-tools/terminal/services/http/api/terminals/events",
            params={"workspace_id": workspace_id, "package_version": binding.package_version},
            headers={"X-Backyard-Workspace-Id": workspace_id, "X-Backyard-Resource-Owner": "workspace-terminal"},
        ))
        try:
            await asyncio.wait_for(absent.wait(), 2)
            assert calls == []
            slot = PluginSlot(binding, "saved", None, owner.gateway_id, state="starting",
                package_digest="a" * 64, base_url="http://127.0.0.1:49152", token="private")
            owner.slots[key] = slot
            owner._publish()
            starting = observe_wait()
            await asyncio.wait_for(starting.wait(), 2)
            assert calls == [] and not pending.done()
            if final_state == "cancelled":
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
                assert calls == []
                return
            slot.state = final_state
            if final_state == "ready":
                slot.receipt = PluginInstanceStatus.model_validate({
                    **binding.model_dump(exclude={"enabled"}), "gateway_id": owner.gateway_id,
                    "instance_scope": "workspace", "instance_id": "original", "management_protocol_version": 1,
                    "extension_contract_version": 1, "status": "ready", "process_id": 1, "capabilities": [],
                    "services": [{"service_id": "http", "service_type": "terminal", "protocol": "http"}],
                })
            else:
                slot.error = "启动回执不匹配"
            owner._publish()
            response = await asyncio.wait_for(pending, 2)
            if final_state == "ready":
                assert response.status_code == 200 and response.text == initial_frame
                assert response.headers["X-Backyard-Plugin-Instance-Id"] == "original"
                assert [request.url.path for request in calls] == ["/services/http/api/terminals/events"]
            else:
                assert response.status_code == 409 and "启动回执不匹配" in response.text
                assert calls == []
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def test_candidate_cleanup_does_not_detach_its_own_plugin(
    plugin_proxy: tuple[FastAPI, list[httpx.Request]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = plugin_proxy
    owner = app.state.service_plugins
    owner.slots.clear()
    adopted = Mock(spec=AdoptedManagedProcess)
    created = Mock(spec=ManagedProcess)
    for plugin_id, process in (("adopted", adopted), ("created", created)):
        binding = PluginBinding(
            package_id="probe.tools", plugin_id=plugin_id, package_version="1.0.0", enabled=True,
        )
        owner.slots[owner.key(binding)] = PluginSlot(
            binding, "candidate", None, owner.gateway_id, package_digest=None, process=process,
        )
    stop = AsyncMock()
    monkeypatch.setattr(owner, "_stop", stop)

    await owner.close(preserve="adopted")

    adopted.detach.assert_called_once_with()
    created.detach.assert_not_called()
    key = ("probe.tools", "created", None)
    stop.assert_awaited_once_with(key, owner.slots[key], ANY)


async def test_plugin_service_rejects_connection_to_same_gateway_without_workspace(
    plugin_proxy: tuple[FastAPI, list[httpx.Request]],
) -> None:
    app, calls = plugin_proxy
    registry = app.state.registry
    gateway_id = "gateway_" + "b" * 32
    workspace_id = "12345678-1234-5678-1234-567812345678"
    first = RemoteGatewayConnection(
        connection_id="rgw_workspace", name="Workspace route", host="example.com", port=22,
        username="test", private_key_path=None, ssh_config_host=None, remote_gateway_port=8014,
        remote_gateway_id=gateway_id, protocol_version=FEDERATION_PROTOCOL_VERSION, source_owner="manual",
    )
    second = replace(first, connection_id="rgw_unrelated")
    registry.apply_remote_projection_snapshot(connection=first, projections=(WorkspaceTarget(
        gateway_id=gateway_id, workspace_id=workspace_id, name="Original", root_path=None,
        backend_url="http://target", connection_kind="remote_gateway", owner="remote_projection",
        remote_gateway_connection_ids=(first.connection_id,),
    ),))
    registry.apply_remote_projection_snapshot(connection=second, projections=())
    assert registry.remote_gateway_connection(second.connection_id).remote_gateway_id == gateway_id
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/api/gateway/service-plugins/backyard.developer-tools/terminal/instances/original/services/http/api/terminals/events",
            params={"workspace_id": workspace_id, "package_version": "1.0.0"},
            headers={TARGET_GATEWAY_ID_HEADER: gateway_id, "X-Backyard-Gateway-Connection-Id": second.connection_id,
                     "X-Request-ID": "terminal-unassociated"},
        )
    assert response.status_code == 409 and "明确 Gateway 连接不属于所选工作区" in response.text
    assert response.headers["X-Request-ID"] == "terminal-unassociated"
    assert calls == []


async def test_install_submits_original_operation_to_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accepted: list[str] = []

    class Installations:
        async def start(self, payload: InstallPluginRequest, *, shared_stream) -> PluginInstallOperationDTO:
            assert shared_stream is None
            accepted.append(payload.operation_id)
            return PluginInstallOperationDTO(gateway_id=payload.gateway_id, operation_id=payload.operation_id,
                status="pending", artifact=FrozenPluginInstallArtifact(source_kind="local_zip",
                    package_id="demo.plugin", package_version="1.0.0", digest="sha256:" + "a" * 64,
                    path=payload.path))

    request = cast(Request, SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(plugin_installations=Installations())),
        state=SimpleNamespace(request_id="install-request"),
    ))
    monkeypatch.setattr(management_plugins, "relay", AsyncMock(return_value=None))
    payload = InstallPluginRequest(gateway_id="gateway_" + "a" * 32, operation_id="install-1",
        path="/tmp/plugin.zip")
    result = await management_plugins.install(payload, request, GatewayAuthContext(kind="local"), Mock())

    assert result.data is not None
    assert result.data.operation_id == "install-1"
    assert accepted == ["install-1"]


async def test_private_input_write_returns_owner_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway_id = "gateway_" + "a" * 32
    written: list[str] = []
    reference = PluginPrivateInputReference(gateway_id=gateway_id, package_id="demo.plugin",
        source_key="gateway_user_override", package_version="1.0.0",
        plugin_id="demo", parameter_pointer="/token", version="a" * 32)

    class PrivateInputs:
        def write(self, **_: object) -> PluginPrivateInputReference:
            written.append("secret")
            return reference

    declaration = SimpleNamespace(contributes=SimpleNamespace(configuration={}))
    owner = SimpleNamespace(gateway_id=gateway_id, private_inputs=PrivateInputs(), declaration=lambda _: declaration)
    document = SimpleNamespace(writable=True, source_effective={})
    request = cast(Request, SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(gateway_config_reload=SimpleNamespace(
            get_source_document=lambda **_: document))),
        state=SimpleNamespace(request_id="private-input-request"),
    ))
    payload = PluginPrivateInputWriteRequest(gateway_id=gateway_id, package_id="demo.plugin", plugin_id="demo",
        package_version="1.0.0", source_key="gateway_user_override", parameter_pointer="/token",
        value=Secret("secret"))
    monkeypatch.setattr(management_plugins, "relay", AsyncMock(return_value=None))
    monkeypatch.setattr(management_plugins, "plugin_parameters", lambda _: {})
    monkeypatch.setattr(management_plugins, "validate_private_input", lambda *args: None)

    async def run_sync(callback, **_kwargs):
        return callback()

    monkeypatch.setattr(management_plugins, "run_sync_shielded", run_sync)
    result = await management_plugins.write_gateway_private_input(payload, request, Response(),
        GatewayAuthContext(kind="local"), cast(GatewayPluginRuntime, owner))

    assert result.data == reference
    assert written == ["secret"]


async def test_service_path_cannot_escape_declared_service(plugin_proxy: tuple[FastAPI, list[httpx.Request]]) -> None:
    app, calls = plugin_proxy
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/api/gateway/service-plugins/probe.tools/probe/instances/original/services/echo/%252e%252e/internal?package_version=1.0.0")
    assert response.status_code == 422
    assert calls == []


@pytest.mark.parametrize("header", sorted(HOP_BY_HOP_HEADERS))
async def test_native_service_publishes_identity_and_filters_hop_headers(
    plugin_proxy: tuple[FastAPI, list[httpx.Request]], header: str,
) -> None:
    app, _ = plugin_proxy
    owner = app.state.service_plugins
    await owner.client.aclose()
    owner.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200,
        headers={"X-Backyard-Plugin-Package-Digest": "forged", "X-Backyard-Plugin-Instance-Id": "forged",
                 header: "upstream-hop", "X-Kept": "end-to-end"},
        json={"result": "ready"})))
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/api/gateway/service-plugins/probe.tools/probe/instances/original/services/echo/read?package_version=1.0.0")
    assert response.status_code == 200
    assert response.headers["X-Backyard-Plugin-Package-Digest"] == "a" * 64
    assert response.headers["X-Backyard-Plugin-Instance-Id"] == "original"
    assert response.headers["X-Backyard-Plugin-Gateway-Id"] == owner.gateway_id
    assert header not in response.headers
    assert response.headers["X-Kept"] == "end-to-end"
    assert response.json() == {"result": "ready"}


async def test_service_replaces_duplicate_request_ids_and_drops_caller_credentials(
    plugin_proxy: tuple[FastAPI, list[httpx.Request]],
) -> None:
    app, calls = plugin_proxy
    private_headers = ["X-Local-Token", "X-Backyard-Federation-Token", "Cookie",
        "X-Backyard-Resource-Owner", "X-Backyard-Navigation-Actor",
        "X-Backyard-Error-Context"]
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/api/gateway/service-plugins/probe.tools/probe/instances/original/services/echo/read?package_version=1.0.0",
            headers=[("X-Request-ID", "authoritative-request"), ("x-request-id", "forged-request"),
                     *[(name, "attacker") for name in private_headers], ("Accept", "application/json")])
    assert response.status_code == 502
    assert response.headers.get_list("X-Request-ID") == ["authoritative-request"]
    assert response.json()["request_id"] == "authoritative-request"
    assert len(calls) == 1
    assert calls[0].headers.get_list("X-Request-ID") == ["authoritative-request"]
    assert calls[0].headers.get_list("X-Local-Token") == ["private"]
    assert calls[0].headers["Accept"] == "application/json"
    for name in private_headers[1:]:
        assert name not in calls[0].headers


@pytest.mark.parametrize(("workspace_id", "binding_workspace", "expected_status"), [
    ("00000000-0000-4000-8000-000000000001", None, 502),
    ("00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000001", 502),
    ("invalid", None, 422),
    ("00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002", 422),
])
async def test_gateway_service_keeps_caller_workspace_separate_from_instance(
    plugin_proxy: tuple[FastAPI, list[httpx.Request]], monkeypatch: pytest.MonkeyPatch,
    workspace_id: str, binding_workspace: str | None, expected_status: int,
) -> None:
    app, calls = plugin_proxy
    registry = app.state.registry
    monkeypatch.setattr(registry, "resolve", lambda key: WorkspaceTarget(gateway_id=registry.gateway_id,
        workspace_id=key[1], name="caller", root_path="/caller", backend_url="", connection_kind="local"))
    if binding_workspace:
        # 真实 Workspace 路由必须命中 Workspace 槽位，不能借用 Gateway 级同名服务。
        owner = app.state.service_plugins
        original = owner.slots.pop(("probe.tools", "probe", None))
        original.binding = original.binding.model_copy(update={"workspace_id": binding_workspace})
        original.receipt = original.receipt.model_copy(update={"workspace_id": binding_workspace, "instance_scope": "workspace"})
        owner.slots[owner.key(original.binding)] = original
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/api/gateway/service-plugins/probe.tools/probe/instances/original/services/echo/read",
            params={"package_version": "1.0.0", **({"workspace_id": binding_workspace} if binding_workspace else {})},
            headers={"X-Backyard-Workspace-Id": workspace_id})
    assert response.status_code == expected_status
    if expected_status == 502:
        assert calls[0].headers.get_list("X-Backyard-Workspace-Id") == [workspace_id]
    else:
        assert calls == []


@pytest.mark.parametrize("instance_id", ["", "original", "wrong-instance"])
async def test_relay_preserves_native_service_identity(instance_id: str) -> None:
    request = Request({"type": "http", "headers": []})
    response = httpx.Response(200, headers={"X-Backyard-Plugin-Gateway-Id": "native-gateway",
        "X-Backyard-Plugin-Instance-Id": "original", "X-Backyard-Plugin-Package-Digest": "b" * 64})
    body = UpstreamResponseBody(response)
    route = _ServiceRoute(httpx.URL("http://native/services/mcp"), {}, asyncio.Event(),
        instance_id, "native-gateway", True)
    try:
        if instance_id == "wrong-instance":
            with pytest.raises(ValueError, match="原始实例身份"):
                _ServiceResponse(body, request=request, route=route, response=response)
        else:
            result = _ServiceResponse(body, request=request, route=route, response=response)
            assert result.headers["X-Backyard-Plugin-Instance-Id"] == "original"
            assert result.headers["X-Backyard-Plugin-Gateway-Id"] == "native-gateway"
            assert result.headers["X-Backyard-Plugin-Package-Digest"] == "b" * 64
    finally:
        await body.aclose()


async def test_creation_handoff_observes_completed_start_before_marking_signature_processed() -> None:
    """启动持拓扑锁时收到创建通知，不能把尚未交接的启动完成误记为已处理。"""
    target = WorkspaceTarget(gateway_id="gateway_" + "a" * 32,
        workspace_id="12345678-1234-5678-1234-567812345678", name="new", root_path="/new",
        backend_url="", connection_kind="local", managed=True,
        plugin_creation={"intent_id": "create-original", "revision": "template-v1", "bindings": []})
    registry = Mock(spec=GatewayWorkspaceRegistry)
    registry.gateway_id = target.gateway_id
    registry.backend_topology_lock = asyncio.Lock()
    registry.targets.return_value = (target,)
    registry.resolve.return_value = target
    registry.backend_owner.return_value = None
    runtime = Mock(spec=GatewayPluginRuntime)
    runtime.workspace_scopes.return_value = set()
    coordinator = WorkspacePluginBindings(registry, runtime)
    coordinator._task = asyncio.current_task()

    async def initialized(current, creation):
        assert current.desired_running
        assert creation.intent_id == "create-original"
        current.plugin_creation = None

    async def refreshed(current):
        assert current.plugin_creation is None

    coordinator._initialize_creation = AsyncMock(side_effect=initialized)
    coordinator._refresh = AsyncMock(side_effect=refreshed)
    async with registry.backend_topology_lock:
        reconciliation = asyncio.create_task(coordinator.reconcile())
        await asyncio.sleep(0)
        target.desired_running = True
        target.backend_url = "http://127.0.0.1:49152"
    await reconciliation
    coordinator._initialize_creation.assert_awaited_once()
    coordinator._refresh.assert_awaited_once()


async def test_creation_handoff_waits_for_original_managed_runtime() -> None:
    target = WorkspaceTarget(gateway_id="gateway_" + "a" * 32,
        workspace_id="12345678-1234-5678-1234-567812345678", name="new", root_path="/new",
        backend_url="", connection_kind="local", managed=True, desired_running=True,
        plugin_creation={"intent_id": "new-default", "revision": "template-v1", "bindings": []})
    registry = Mock(spec=GatewayWorkspaceRegistry)
    registry.gateway_id = target.gateway_id
    registry.backend_topology_lock = asyncio.Lock()
    registry.targets.return_value = (target,)
    registry.resolve.return_value = target
    registry.backend_owner.return_value = None
    registry.has_runtime.return_value = False
    runtime = Mock(spec=GatewayPluginRuntime)
    runtime.workspace_scopes.return_value = set()
    coordinator = WorkspacePluginBindings(registry, runtime)
    coordinator._task = asyncio.current_task()
    coordinator._initialize_creation = AsyncMock()
    coordinator._refresh = AsyncMock()
    await coordinator.reconcile()
    coordinator._initialize_creation.assert_not_awaited()
    coordinator._refresh.assert_not_awaited()
    assert coordinator.states[target.workspace_id].state == "waiting"

    registry.has_runtime.return_value = True
    target.backend_url = "http://127.0.0.1:49152"
    await coordinator.reconcile()
    coordinator._initialize_creation.assert_awaited_once()
    coordinator._refresh.assert_awaited_once()


async def test_shutdown_finishes_accepted_creation_before_backend_topology_is_closed() -> None:
    target = WorkspaceTarget(gateway_id="gateway_" + "a" * 32,
        workspace_id="12345678-1234-5678-1234-567812345678", name="new", root_path="/new",
        backend_url="http://127.0.0.1:49152", connection_kind="local", managed=True, desired_running=True,
        plugin_creation={"intent_id": "create-original", "revision": "template-v1", "bindings": []})
    registry = Mock(spec=GatewayWorkspaceRegistry)
    registry.gateway_id = target.gateway_id
    registry.backend_topology_lock = asyncio.Lock()
    registry.targets.return_value = (target,)
    registry.resolve.return_value = target
    registry.backend_owner.return_value = None
    registry.has_runtime.return_value = True
    runtime = Mock(spec=GatewayPluginRuntime)
    runtime.workspace_scopes.return_value = set()
    coordinator = WorkspacePluginBindings(registry, runtime)
    accepted, closing, validate = asyncio.Event(), asyncio.Event(), asyncio.Event()
    completed: list[str] = []
    registry.remove_commit_observer.side_effect = lambda _observer: closing.set()

    async def initialize(_target, intent):
        accepted.set()
        await validate.wait()
        # 原 Backend 的配置请求还会回调 Gateway，在拓扑锁下校验安装引用。
        async with registry.backend_topology_lock:
            completed.append(intent.intent_id)

    coordinator._initialize_creation = AsyncMock(side_effect=initialize)
    coordinator._refresh = AsyncMock()
    coordinator.start()
    try:
        await accepted.wait()
        shutdown = asyncio.create_task(coordinator.close())
        await closing.wait()
        validate.set()
        await shutdown
        async with registry.backend_topology_lock:
            assert completed == ["create-original"]
        await coordinator.reconcile()
        coordinator._initialize_creation.assert_awaited_once()
    finally:
        validate.set()
        await coordinator.close()


@pytest.fixture
def startup_plugin_handoff():
    target = WorkspaceTarget(gateway_id="gateway_" + "a" * 32,
        workspace_id="12345678-1234-5678-1234-567812345678", name="original", root_path="/original",
        backend_url="http://127.0.0.1:49152", connection_kind="local", managed=True, desired_running=True)
    registry = Mock(spec=GatewayWorkspaceRegistry)
    registry.gateway_id = target.gateway_id
    registry.resolve.return_value = target
    runtime = Mock(spec=GatewayPluginRuntime)
    runtime.apply_scope = AsyncMock(return_value=[])
    coordinator = WorkspacePluginBindings(registry, runtime)
    return target, runtime, coordinator


async def test_shutdown_drains_accepted_startup_handoff_and_rejects_new_refresh(
    startup_plugin_handoff,
) -> None:
    target, runtime, coordinator = startup_plugin_handoff
    accepted, finish, closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    coordinator.registry.remove_commit_observer.side_effect = lambda _observer: closing.set()

    async def read_snapshot(_target, *, startup_generation):
        accepted.set()
        await finish.wait()
        return WorkspacePluginSnapshot(
            activity=WorkspacePluginActivityRequest(activity_revision=0, active=False),
            workspace_id=target.workspace_id, backend_id="original-backend",
            backend_generation=startup_generation, revision="saved", bindings=[], referenced_bindings=[],
        )

    coordinator.read = AsyncMock(side_effect=read_snapshot)
    handoff = asyncio.create_task(coordinator.refresh_startup(target.workspace_id, "generation"))
    await accepted.wait()
    shutdown = asyncio.create_task(coordinator.close())
    try:
        await closing.wait()
        assert not shutdown.done()
        with pytest.raises(RuntimeError, match="正在关闭"):
            await coordinator.refresh_startup(target.workspace_id, "generation")
        with pytest.raises(RuntimeError, match="正在关闭"):
            coordinator.request_refresh(target.workspace_id)
        runtime.apply_scope.assert_not_awaited()
    finally:
        finish.set()
        await shutdown
        result = await handoff

    assert result.state == "ready"
    runtime.apply_scope.assert_awaited_once()


@pytest.mark.parametrize("startup", [True, False])
async def test_handoff_reports_failed_binding_without_rejecting_authenticated_snapshot(
    startup_plugin_handoff, startup: bool,
) -> None:
    target, runtime, coordinator = startup_plugin_handoff
    binding = PluginBinding(package_id="missing.plugin", plugin_id="probe", package_version="1.0.0",
        enabled=True, workspace_id=target.workspace_id)
    snapshot = WorkspacePluginSnapshot(workspace_id=target.workspace_id, backend_id="original-backend",
        activity=WorkspacePluginActivityRequest(activity_revision=0, active=False),
        backend_generation="original-generation", revision="saved", bindings=[binding], referenced_bindings=[binding])
    coordinator.read = AsyncMock(return_value=snapshot)
    slot = PluginSlot(binding, "saved", None, target.gateway_id, package_digest=None,
        state="failed", error="插件包版本不存在")
    runtime.apply_scope.return_value = [PluginSlotStatusDTO.model_validate(slot.describe())]
    request = cast(Request, SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(workspace_plugin_bindings=coordinator, service_plugins=runtime)),
        headers={"X-Backyard-Backend-Generation": "original-generation"},
        state=SimpleNamespace(request_id="original-request"),
    ))
    response = await management_plugins.refresh_workspace(target.workspace_id, WorkspacePluginRefreshRequest(bindings=[]), request, wait_for_handoff=startup)
    if not startup:
        assert response.data is not None and response.data.state == "waiting"
        await coordinator._refresh(target)
    state = coordinator.states[target.workspace_id]
    assert state.state == "failed" and state.workspace_id == target.workspace_id
    assert state.error and "missing.plugin/probe" in state.error
    assert coordinator.snapshots[target.workspace_id] == snapshot
    runtime.apply_scope.assert_awaited_once_with([binding], revision="saved", workspace_id=target.workspace_id,
        parameters={})


@pytest.mark.parametrize(("failure", "state"), [
    ("transport", "waiting"), ("backend-unavailable", "waiting"),
    ("authentication", "failed"), ("identity", "failed"),
])
async def test_startup_handoff_still_rejects_unverified_configuration_owner(
    startup_plugin_handoff, failure: str, state: str,
) -> None:
    target, runtime, coordinator = startup_plugin_handoff
    request = httpx.Request("GET", target.backend_url + "/api/internal/service-plugins/bindings")
    error = {
        "transport": httpx.ConnectError("owner 不可达", request=request),
        "backend-unavailable": ManagedBackendUnavailableError("Backend 尚未运行"),
        "authentication": httpx.HTTPStatusError("认证失败", request=request, response=httpx.Response(403, request=request)),
        "identity": ValueError("原配置 owner 身份不符"),
    }[failure]
    coordinator.read = AsyncMock(side_effect=error)
    with pytest.raises(type(error)) as rejected:
        await coordinator.refresh_startup(target.workspace_id, "original-generation")
    assert rejected.value is error
    assert coordinator.snapshots == {}
    runtime.apply_scope.assert_not_awaited()
    assert coordinator.states[target.workspace_id].state == state


@pytest.mark.parametrize("waiting", [True, False])
async def test_refresh_delivers_exact_static_service_ui_without_waiting_for_runtime(
    startup_plugin_handoff, waiting: bool,
) -> None:
    """无密参交接也携带声明；waiting 不借旧运行 revision 切换文案。"""
    import commentjson

    from app.schemas.gateway.service_plugin import (
        ServicePluginManifest,
        WorkspacePluginConfigurationDTO,
    )

    target, runtime, coordinator = startup_plugin_handoff
    manifest = commentjson.loads((Path.cwd() / "plugins/developer-tools/plugin.jsonc").read_text())
    plugin = ServicePluginManifest.model_validate(next(item for item in manifest["plugins"] if item["id"] == "terminal"))
    binding = PluginBinding(package_id=manifest["package_id"], plugin_id=plugin.id,
        package_version=manifest["version"], workspace_id=target.workspace_id, enabled=True)
    runtime.declaration = Mock(return_value=plugin)
    state = WorkspacePluginConfigurationDTO(workspace_id=target.workspace_id,
        state="waiting" if waiting else "ready", revision="older-runtime")
    coordinator.request_refresh = Mock(return_value=state)
    coordinator.refresh_startup = AsyncMock(return_value=state)
    request = cast(Request, SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(workspace_plugin_bindings=coordinator, service_plugins=runtime)),
        headers={"X-Backyard-Backend-Generation": "original-generation"},
        state=SimpleNamespace(request_id="activity-ui"),
    ))
    response = await management_plugins.refresh_workspace(target.workspace_id,
        WorkspacePluginRefreshRequest(bindings=[binding]), request, wait_for_handoff=not waiting)
    assert response.data is not None
    assert response.data.revision == "older-runtime"
    declaration, = response.data.service_ui
    assert declaration.binding == binding
    assert declaration.services["http"].tools["exec_command"].activity.running["zh-cn"] == "正在执行命令"
    assert "socket" not in declaration.services
    runtime.declaration.assert_called_once_with(binding)
    runtime.apply_scope.assert_not_awaited()


async def test_workspace_stops_do_not_hold_topology_or_serialize_unrelated_targets():
    registry = Mock(spec=GatewayWorkspaceRegistry)
    registry.gateway_id = "gateway_" + "a" * 32
    registry.backend_topology_lock = asyncio.Lock()
    registry.backend_owner.return_value = None
    targets = [WorkspaceTarget(gateway_id=registry.gateway_id,
        workspace_id=f"12345678-1234-5678-1234-56781234567{index}", name=f"w{index}", root_path=f"/w{index}",
        backend_url="", connection_kind="local", managed=True, desired_running=False) for index in (1, 2)]
    registry.targets.return_value = targets
    registry.resolve.side_effect = {item.key: item for item in targets}.__getitem__
    runtime = Mock(spec=GatewayPluginRuntime)
    runtime.workspace_scopes.return_value = set()
    entered, release, other = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def settle(entries, *, revision, workspace_id):
        assert entries == [] and revision == "workspace-stopped"
        if workspace_id == targets[0].workspace_id:
            entered.set()
            await release.wait()
        else:
            other.set()
        return []

    runtime.apply_scope = AsyncMock(side_effect=settle)
    coordinator = WorkspacePluginBindings(registry, runtime)
    coordinator._task = asyncio.current_task()
    applying = asyncio.create_task(coordinator.reconcile())
    try:
        async with asyncio.timeout(2):
            await entered.wait()
            async with registry.backend_topology_lock:
                await other.wait()
        assert not applying.done()
    finally:
        release.set()
        await applying
    assert runtime.apply_scope.await_count == 2

async def test_activity_retries_incomplete_handoff_and_keeps_current_revision(startup_plugin_handoff):
    target, runtime, coordinator = startup_plugin_handoff
    active = WorkspacePluginActivityRequest(activity_revision=2, active=True)
    snapshot = WorkspacePluginSnapshot(workspace_id=target.workspace_id, backend_id="original-backend",
        activity=active, backend_generation="generation", revision="saved", bindings=[], referenced_bindings=[])
    coordinator.read = AsyncMock(return_value=snapshot)
    runtime.apply_scope.side_effect = [RuntimeError("激活未完成"), []]
    with pytest.raises(RuntimeError, match="激活未完成"):
        await coordinator.update_activity(target.workspace_id, "generation", active)
    assert coordinator.states[target.workspace_id].state == "waiting"
    await coordinator.update_activity(target.workspace_id, "generation", active)
    assert coordinator.states[target.workspace_id].state == "ready"
    await coordinator.update_activity(target.workspace_id, "generation",
        WorkspacePluginActivityRequest(activity_revision=1, active=False))
    assert runtime.apply_scope.await_count == 2
    assert coordinator.snapshots[target.workspace_id].activity == active
    with pytest.raises(ValueError, match="同一活动修订"):
        await coordinator.update_activity(target.workspace_id, "generation",
            WorkspacePluginActivityRequest(activity_revision=2, active=False))
    runtime.set_workspace_active.assert_called_with(target.workspace_id, True, retained=[])


async def test_stale_activity_keeps_retained_bindings_until_new_owner(startup_plugin_handoff):
    target, runtime, coordinator = startup_plugin_handoff
    binding = PluginBinding(package_id="probe.tools", plugin_id="probe", package_version="1.0.0",
        enabled=True, workspace_id=target.workspace_id)
    held = WorkspacePluginSnapshot(workspace_id=target.workspace_id, backend_id="backend",
        activity=WorkspacePluginActivityRequest(activity_revision=2, active=False),
        backend_generation="generation", revision="saved", bindings=[binding], referenced_bindings=[binding],
        retained_bindings=[binding])
    stale = held.model_copy(update={
        "activity": WorkspacePluginActivityRequest(activity_revision=1, active=False), "retained_bindings": [],
    })
    await coordinator._apply_snapshot(target, held)
    await coordinator._apply_snapshot(target, stale)
    assert coordinator.snapshots[target.workspace_id] == held
    runtime.set_workspace_active.assert_called_with(target.workspace_id, False, retained=[binding])
    assert runtime.apply_scope.await_count == 1

    # 新代次从自己的活动修订开始，不能继续维护上一代留下的资源。
    await coordinator._apply_snapshot(target, stale.model_copy(update={"backend_generation": "replacement"}))
    runtime.set_workspace_active.assert_called_with(target.workspace_id, False, retained=[])
    assert runtime.apply_scope.await_count == 2


async def test_handoff_applies_new_revision_even_when_bindings_are_unchanged(startup_plugin_handoff):
    target, runtime, coordinator = startup_plugin_handoff
    saved = WorkspacePluginSnapshot(workspace_id=target.workspace_id, backend_id="backend",
        activity=WorkspacePluginActivityRequest(activity_revision=0, active=False),
        backend_generation="generation", revision="initial", bindings=[], referenced_bindings=[])
    await coordinator._apply_snapshot(target, saved)
    await coordinator._apply_snapshot(target, saved.model_copy(update={"revision": "committed"}))
    assert [call.kwargs["revision"] for call in runtime.apply_scope.await_args_list] == ["initial", "committed"]
    assert coordinator.states[target.workspace_id].revision == "committed"
