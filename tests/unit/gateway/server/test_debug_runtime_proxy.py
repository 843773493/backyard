from __future__ import annotations

import asyncio
import json
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse

from app.core.trace_middleware import TraceMiddleware
from app.gateway.auth import GatewayAuthContext
from app.gateway.runtime.service_plugins.runtime import GatewayPluginRuntime, PluginSlot
from app.gateway.server import service_plugin_proxy
from app.schemas.gateway.service_plugin import PluginBinding, PluginDebuggerContribution


@pytest.fixture
def debug_runtime_proxy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    workspace_id = str(uuid4())
    debugger = PluginDebuggerContribution(
        type="node",
        label="Node.js",
        configuration_schema={"type": "object", "properties": {"program": {"type": "string"}}},
        service_id="dap",
        dap_version=1,
        capabilities=["supportsConfigurationDoneRequest"],
    )
    gateway_id = "gateway_" + "a" * 32
    instance_id = "instance-original"
    binding = PluginBinding(package_id="backyard.developer-tools", plugin_id="debugging",
        package_version="0.1.0", workspace_id=workspace_id, enabled=True)
    slot = PluginSlot(
        binding=binding, gateway_id=gateway_id, package_digest="b" * 64,
        base_url="http://127.0.0.1:49152", token="private-runtime-token", state="ready",
        revision="revision-1",
        receipt=SimpleNamespace(instance_id=instance_id, extension_contract_version=1, services=[
            SimpleNamespace(service_id="dap", protocol="dap"),
        ]),
        declaration=SimpleNamespace(
            runtime="node",
            contributes=SimpleNamespace(debuggers=[debugger], commands=[]),
        ),
    )
    owner = GatewayPluginRuntime.__new__(GatewayPluginRuntime)
    owner.gateway_id = gateway_id
    owner.slots = {owner.key(binding): slot}

    @contextmanager
    def native_gateway(*_args, **_kwargs):
        yield None

    monkeypatch.setattr(service_plugin_proxy, "management_gateway_route", native_gateway)
    monkeypatch.setattr(
        service_plugin_proxy,
        "verify_gateway_access",
        lambda **_kwargs: GatewayAuthContext(kind="local"),
    )

    forwarded: list[str] = []
    forwarded_event = threading.Event()
    release_upstream = asyncio.Event()

    class Upstream:
        close_code = None
        close_reason = ""

        async def send(self, message: str) -> None:
            forwarded.append(message)
            forwarded_event.set()

        async def __aiter__(self):
            await release_upstream.wait()
            if False:
                yield ""

    upstream = Upstream()

    class UpstreamContext:
        async def __aenter__(self):
            return upstream

        async def __aexit__(self, *_args):
            release_upstream.set()

    def fake_connect(url: str, **kwargs):
        assert kwargs["proxy"] is None, "Debug 插件控制通道必须直连"
        assert kwargs["additional_headers"]["X-Local-Token"] == "private-runtime-token"
        assert url in {"ws://127.0.0.1:49152/debug-runtime", "ws://127.0.0.1:49152/services/dap/control"}
        return UpstreamContext()

    monkeypatch.setattr(service_plugin_proxy, "connect", fake_connect)
    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    service_plugin_proxy.register_service_plugin_proxy(app, {})
    app.state.service_plugins = owner
    app.state.registry = SimpleNamespace(gateway_id=gateway_id,
        resolve=lambda key: SimpleNamespace(connection_kind="local"))

    return app, workspace_id, debugger, slot, forwarded, forwarded_event


def test_plugin_service_websocket_keeps_direct_control_and_original_frames(debug_runtime_proxy) -> None:
    app, workspace_id, _debugger, slot, forwarded, forwarded_event = debug_runtime_proxy
    path = (
        "/api/gateway/service-plugins/backyard.developer-tools/debugging/instances/"
        f"{slot.receipt.instance_id}/services/dap/control?package_version=0.1.0&workspace_id={workspace_id}"
    )
    with TestClient(app) as client, client.websocket_connect(path, headers={"X-Local-Token": "local-auth"}) as socket:
        socket.send_text("original-control-frame")
        assert forwarded_event.wait(2)
    assert forwarded == ["original-control-frame"]


def test_debug_runtime_route_sends_exact_ready_identity_and_relays_control_frames(
    debug_runtime_proxy,
) -> None:
    app, workspace_id, debugger, slot, forwarded, forwarded_event = debug_runtime_proxy
    path = (
        "/api/gateway/service-plugins/backyard.developer-tools/debugging/instances/"
        f"{slot.receipt.instance_id}/debug-runtime?package_version=0.1.0&workspace_id={workspace_id}"
    )
    request = {
        "version": 1,
        "type": "request",
        "request_id": "request-1",
        "operation_id": "operation-1",
        "run_id": "run-1",
        "operation": "launch",
        "payload": {"node_executable": "/target/node", "script_path": "/target/main.js",
                    "args": [], "working_directory": "/target", "break_on_start": True},
    }
    with TestClient(app) as client, client.websocket_connect(path, headers={
        "X-Local-Token": "local-auth",
        "X-Backyard-Workspace-Id": workspace_id,
    }) as socket:
        ready = socket.receive_json()
        assert ready == {
            "version": 1,
            "type": "ready",
            "gateway_id": slot.gateway_id,
            "workspace_id": workspace_id,
            "package_id": "backyard.developer-tools",
            "plugin_id": "debugging",
            "package_version": "0.1.0",
            "package_digest": slot.package_digest,
            "extension_contract_version": 1,
            "declaration_revision": "revision-1",
            "instance_id": slot.receipt.instance_id,
            "service_id": "dap",
            "contract_version": 1,
            "debuggers": [debugger.model_dump(mode="json")],
        }
        socket.send_json(request)
        assert forwarded_event.wait(2)
        assert [json.loads(frame) for frame in forwarded] == [request]


def test_debug_runtime_route_rejects_query_credentials_before_opening_an_upstream(
    debug_runtime_proxy,
) -> None:
    app, workspace_id, _debugger, slot, forwarded, _event = debug_runtime_proxy
    path = (
        "/api/gateway/service-plugins/backyard.developer-tools/debugging/instances/"
        f"{slot.receipt.instance_id}/debug-runtime?package_version=0.1.0&workspace_id={workspace_id}&token=secret"
    )
    with pytest.raises(WebSocketDenialResponse) as denied, TestClient(app) as client, client.websocket_connect(
        path, headers={
            "X-Local-Token": "local-auth",
            "X-Backyard-Workspace-Id": workspace_id,
        },
    ):
        pass
    assert denied.value.status_code == 403
    assert forwarded == []
