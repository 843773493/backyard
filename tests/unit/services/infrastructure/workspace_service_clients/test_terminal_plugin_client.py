from __future__ import annotations

import json
import logging
from unittest.mock import Mock

import httpx
import pytest

from app.abstractions.terminal.resources import (
    ManagedTerminalCommand,
    TerminalRequestError,
)
from app.abstractions.workspace_resources import ResourceRequestNotDispatched
from app.protocol.event_stream import encode_event
from app.schemas.gateway.service_plugin import PluginBinding, PluginServiceReference
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.gateway_client_common import (
    GatewayCall,
    GatewayRequests,
    GatewayTransportConnection,
)
from app.services.infrastructure.terminal_plugin_client import TerminalPluginClient
from tests.support.resource_owners.sessions import WORKSPACE_ID

TERMINAL_ID = "term_00000000400070008000000000000001"


def test_terminal_client_rejects_another_plugin_binding() -> None:
    with pytest.raises(ValueError, match="只能消费 backyard.developer-tools/terminal"):
        TerminalPluginClient(workspace_id=WORKSPACE_ID, binding=PluginBinding(
            package_id="another.tools", package_version="0.1.0", plugin_id="terminal",
            enabled=True, workspace_id=WORKSPACE_ID,
        ))


@pytest.fixture
async def terminal_plugin_client():
    client = TerminalPluginClient(gateway_url="http://terminal.test", workspace_id=WORKSPACE_ID,
        binding=PluginBinding(package_id="backyard.developer-tools", package_version="0.1.0",
            plugin_id="terminal", enabled=True, workspace_id=WORKSPACE_ID))
    yield client
    await client.aclose()


def _terminal_record(status: str = "running") -> dict[str, object]:
    return {
        "terminal_id": TERMINAL_ID, "workspace_id": WORKSPACE_ID,
        "status": status, "transport_owner_revision": 3, "cwd_relative": "app",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [None, {"shell": "powershell.exe", "login": True, "command": "pwd", "tty": False}])
async def test_create_sends_owner_identity_and_optional_managed_command(
    terminal_plugin_client: TerminalPluginClient, monkeypatch: pytest.MonkeyPatch,
    managed: ManagedTerminalCommand | None,
) -> None:
    captured: dict[str, object] = {}

    async def request(call: GatewayCall, path: str, payload: dict[str, object]) -> dict[str, object]:
        assert (call.method, path) == ("POST", "/api/terminals")
        captured.update(payload)
        receipt = _terminal_record()
        if managed:
            receipt.update(command=managed["shell"], last_command=managed["command"], last_command_status="running")
        return {"data": receipt}

    monkeypatch.setattr(terminal_plugin_client, "_json_request", request)
    result = await terminal_plugin_client.create_terminal(
        terminal_id=TERMINAL_ID, owner_revision=3, title="用户终端", cwd="/workspace/app", managed=managed,
    )
    assert captured["workspace_id"] == WORKSPACE_ID
    assert captured["terminal_id"] == TERMINAL_ID
    assert captured["owner_revision"] == 3
    assert not {"session_id", "source_thread_id", "retention_scope", "thread_associations"} & captured.keys()
    assert result["transport_owner_revision"] == 3
    assert isinstance(result["transport_owner_revision"], int)
    assert "cwd" not in result
    if managed:
        assert captured["managed"] == managed
        assert result["command"] == "powershell.exe"
    else:
        assert not {"managed", "command", "args"} & captured.keys()


@pytest.mark.asyncio
async def test_plain_shell_is_not_a_managed_command_receipt(
    terminal_plugin_client: TerminalPluginClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def request(call: GatewayCall, path: str, payload: object) -> dict[str, object]:
        return {"data": _terminal_record()}

    monkeypatch.setattr(terminal_plugin_client, "_json_request", request)
    with pytest.raises(ConnectionError, match="未确认受管命令"):
        await terminal_plugin_client.create_terminal(
            terminal_id=TERMINAL_ID, owner_revision=3, title="命令", cwd=".",
            managed={"command": "pwd", "shell": None, "login": True, "tty": False},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [
    {}, {"completion_event_id": None}, {"transport_owner_revision": 4}, {"completed_output": None},
    {"last_command_exit_code": None}, {"release_reason": "creation_cancelled"}, {"status": "running"},
])
async def test_create_requires_authorized_complete_receipt(
    terminal_plugin_client: TerminalPluginClient, monkeypatch: pytest.MonkeyPatch, override: dict[str, object],
) -> None:
    async def request(call, path, payload):
        return {"data": {
            **_terminal_record("deleted"), "release_reason": "completed_on_create", "completed_output": "",
            "last_command": "pwd", "last_command_exit_code": 0, "last_command_status": "completed",
            "reconciliation_status": "verified", "completion_observed_by_model": True,
            "completion_event_id": "event", **override,
        }}

    monkeypatch.setattr(terminal_plugin_client, "_json_request", request)
    managed: ManagedTerminalCommand = {"command": "pwd", "shell": None, "login": False, "tty": False}
    if override:
        managed["finish_within_ms"] = 200
    with pytest.raises(ConnectionError, match="创建完成回执无效"):
        await terminal_plugin_client.create_terminal(
            terminal_id=TERMINAL_ID, owner_revision=3, title="命令", cwd=".", managed=managed,
        )


@pytest.mark.asyncio
async def test_delete_preserves_complete_nested_transport_receipt(
    terminal_plugin_client: TerminalPluginClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def request(call: GatewayCall, path: str, payload: object = None) -> dict[str, object]:
        assert (call.method, path, payload) == ("DELETE", f"/api/terminals/{TERMINAL_ID}", None)
        return {"data": {"deleted": True, "terminal_id": TERMINAL_ID, "terminal": _terminal_record("deleted")}}

    monkeypatch.setattr(terminal_plugin_client, "_json_request", request)
    result = await terminal_plugin_client.delete_resource(TERMINAL_ID)
    assert result["deleted"] is True
    assert result["terminal"] == _terminal_record("deleted")


@pytest.mark.asyncio
async def test_list_is_workspace_transport_only_and_hides_direct_attach_url(
    terminal_plugin_client: TerminalPluginClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def request(call: GatewayCall, path: str, payload: object = None) -> dict[str, object]:
        assert (call.method, path, payload) == ("GET", "/api/terminals", None)
        return {"data": [{**_terminal_record(), "attach_url": "http://terminal.test/direct"}]}

    monkeypatch.setattr(terminal_plugin_client, "_json_request", request)
    result = await terminal_plugin_client.list_resources()
    assert result == [_terminal_record()]


@pytest.mark.asyncio
async def test_selected_summaries_preserve_gateway_scope_and_send_resource_filter(
    terminal_plugin_client: TerminalPluginClient, monkeypatch: pytest.MonkeyPatch,
    resource_http,
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"data": [_terminal_record()]})

    monkeypatch.setattr("app.services.infrastructure.gateway_plugin_transport.get_gateway_local_token", lambda: "test-token")
    resource_http(respond)
    assert await terminal_plugin_client.list_resources(resource_ids=frozenset({TERMINAL_ID})) == [_terminal_record()]
    assert await terminal_plugin_client.list_resources(resource_ids=frozenset()) == []
    assert len(requests) == 1
    assert requests[0].url.params.get_list("resource_id") == [TERMINAL_ID]
    assert requests[0].url.params["workspace_id"] == WORKSPACE_ID
    assert requests[0].url.params["package_version"] == "0.1.0"


@pytest.mark.asyncio
@pytest.mark.parametrize("for_stop", [False, True])
@pytest.mark.parametrize("retained", [None, [], ["session/thread", None]])
async def test_revision_and_one_use_grant_consume_internal_owner_transport(
    terminal_plugin_client: TerminalPluginClient, monkeypatch: pytest.MonkeyPatch, for_stop: bool, retained,
) -> None:
    calls: list[tuple[str, str, object]] = []

    async def request(call: GatewayCall, path: str, payload: object = None, *, service=None) -> dict[str, object]:
        if service is not None:
            service.append(PluginServiceReference(gateway_id="gateway_test", package_id="backyard.developer-tools",
                package_version="0.1.0", plugin_id="terminal", instance_id="original", service_id="socket",
                workspace_id=WORKSPACE_ID))
        calls.append((call.method, path, payload))
        return {"data": {"grant_token": "single-use", "owner_revision": 4}}

    monkeypatch.setattr(terminal_plugin_client, "_json_request", request)
    await terminal_plugin_client.sync_owner_revision(TERMINAL_ID, 4, for_stop=for_stop, retained_associations=retained)
    result = await terminal_plugin_client.issue_transport_grant(TERMINAL_ID, owner_revision=4, association="session/thread")
    assert result["grant_token"] == "single-use"
    assert calls == [
        ("POST", f"/api/terminals/{TERMINAL_ID}/owner-revision", {
            "owner_revision": 4, "for_stop": for_stop, "retained_associations": retained,
        }),
        ("POST", f"/api/terminals/{TERMINAL_ID}/transport-grant", {"owner_revision": 4, "association": "session/thread"}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation, data, stage", [
    ("list", "/private/terminal", "list.data"),
    ("list", ["/private/terminal"], "list.item"),
    ("get", "/private/terminal", "record.data"),
    ("read", "/private/terminal", "envelope.data"),
    ("read", {"terminal": "/private/terminal"}, "envelope.terminal"),
    ("grant", "/private/terminal", "grant.data"),
    ("grant", {"grant_token": "temporary-grant-secret"}, "grant.service"),
    ("get", _terminal_record("/private/terminal"), "terminal"),
])
async def test_response_protocol_failures_preserve_diagnostics_and_fail_at_the_client(
    terminal_plugin_client: TerminalPluginClient, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, operation: str, data: object, stage: str, resource_http,
) -> None:
    response = {"data": data}
    headers = {} if stage == "grant.service" else {
        "X-Backyard-Plugin-Instance-Id": "original", "X-Backyard-Plugin-Gateway-Id": "gateway_test",
    }
    resource_http(lambda request: httpx.Response(200, json=response, headers=headers))
    with caplog.at_level(logging.ERROR), pytest.raises(TypeError) as caught:
        if operation == "list":
            await terminal_plugin_client.list_resources()
        elif operation == "read":
            await terminal_plugin_client.read_terminal(TERMINAL_ID)
        elif operation == "grant":
            await terminal_plugin_client.issue_transport_grant(TERMINAL_ID, owner_revision=3, association=None)
        else:
            await terminal_plugin_client.get_resource(TERMINAL_ID)
    assert str(caught.value) == f"终端管理器响应协议错误: stage={stage}；请查看工作区终端服务日志"
    diagnostic, = [record for record in caplog.records if "终端传输响应协议错误" in record.getMessage()]
    if operation == "grant":
        assert diagnostic.args[-1] is None
        assert "temporary-grant-secret" not in caplog.text
    else:
        assert isinstance(diagnostic.args, tuple) and diagnostic.args[-1] == (data if stage == "terminal" else response)
    if stage == "terminal":
        assert isinstance(caught.value.__cause__, TypeError)
        assert str(caught.value.__cause__) == "Terminal 状态不在协议范围内: /private/terminal"


@pytest.mark.asyncio
async def test_current_config_binding_routes_through_gateway_without_rediscovery(
    workspace_config_snapshots,
) -> None:
    config_service = Mock(spec=ConfigService)
    config_service.get_gateway_connection_url.return_value = "http://gateway.test"
    config_service.get_gateway_connection_timeout_seconds.return_value = 10
    def snapshot(version, enabled=True):
        payload = workspace_config_snapshots.base.to_dict()
        payload["plugins"] = {"runtime": {"entries": [{
            "package_id": "backyard.developer-tools", "plugin_id": "terminal",
            "package_version": version, "enabled": enabled}]}}
        return workspace_config_snapshots.build(payload)
    config_service.get_snapshot.side_effect = [snapshot("0.1.0"), snapshot("0.2.0"), snapshot("0.2.0", False)]
    requests: list[httpx.Request] = []
    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"data": {}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as pool:
        config_service.gateway_requests = GatewayRequests(
            GatewayTransportConnection(config_service=config_service), pool, lambda: "local-token",
        )
        client = TerminalPluginClient(config_service=config_service, workspace_id=WORKSPACE_ID)
        try:
            await client._json_request(GatewayCall.READ, "/api/terminals")
            await client._json_request(GatewayCall.READ, "/api/terminals")
            with pytest.raises(ValueError, match="已关闭"):
                await client._json_request(GatewayCall.READ, "/api/terminals")
        finally:
            await client.aclose()
        assert not pool.is_closed
    assert len(requests) == 2
    assert [request.url.params["package_version"] for request in requests] == ["0.1.0", "0.2.0"]
    for request in requests:
        assert request.url.host == "gateway.test"
        assert request.url.path == "/api/gateway/service-plugins/backyard.developer-tools/terminal/services/http/api/terminals"
        assert request.headers["x-backyard-workspace-id"] == WORKSPACE_ID
        assert request.headers["x-backyard-resource-owner"] == "workspace-terminal"
        assert request.headers["x-local-token"]
        assert request.extensions["timeout"]["read"] == 10


@pytest.mark.asyncio
async def test_changes_use_gateway_workspace_scope_and_ignore_heartbeat(
    terminal_plugin_client: TerminalPluginClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = []

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "application/x-ndjson"},
            content=(b'{"type":"heartbeat"}\n'
                + encode_event("terminals_changed", {"resource_ids": None}).encode()
                + encode_event("terminals_changed", {"resource_ids": [TERMINAL_ID]}).encode()
                + b'{"type":"heartbeat"}\n'))

    monkeypatch.setattr("app.services.infrastructure.gateway_plugin_transport.get_gateway_local_token", lambda: "test-token")
    terminal_plugin_client._transport._events = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    changes = terminal_plugin_client.changes()
    assert await anext(changes) is None
    assert await anext(changes) == frozenset({TERMINAL_ID})
    with pytest.raises(ConnectionError, match="已结束"):
        await anext(changes)
    assert len(requests) == 1
    request = requests[0]
    assert request.url.path == "/api/gateway/service-plugins/backyard.developer-tools/terminal/services/http/api/terminals/events"
    assert request.url.params["workspace_id"] == WORKSPACE_ID
    assert request.url.params["package_version"] == "0.1.0"
    assert request.headers["X-Backyard-Workspace-Id"] == WORKSPACE_ID
    assert request.headers["X-Local-Token"] == "test-token"


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ['{}', '{"resource_ids":false}', '{"resource_ids":[1]}'])
async def test_changes_reject_invalid_resource_identity(
    terminal_plugin_client: TerminalPluginClient, monkeypatch: pytest.MonkeyPatch, data: str,
) -> None:
    monkeypatch.setattr("app.services.infrastructure.gateway_plugin_transport.get_gateway_local_token", lambda: "test-token")
    terminal_plugin_client._transport._events = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-type": "application/x-ndjson"},
            content=encode_event("terminals_changed", json.loads(data)).encode())))
    with pytest.raises(TypeError, match="resource_ids"):
        await anext(terminal_plugin_client.changes())


@pytest.mark.asyncio
async def test_changes_preserve_http_error_status(
    terminal_plugin_client: TerminalPluginClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.services.infrastructure.gateway_plugin_transport.get_gateway_local_token", lambda: "test-token")
    terminal_plugin_client._transport._events = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(503, json={"detail": "plugin stopped"})))
    with pytest.raises(TerminalRequestError) as caught:
        await anext(terminal_plugin_client.changes())
    assert caught.value.status == 503


@pytest.mark.asyncio
async def test_changes_report_transport_failure_stage_and_type(
    terminal_plugin_client: TerminalPluginClient, resource_http,
) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("peer closed without response", request=request)

    resource_http(fail)
    with pytest.raises(ConnectionError, match="打开订阅.*RemoteProtocolError") as caught:
        await anext(terminal_plugin_client.changes())
    assert isinstance(caught.value.__cause__, httpx.RemoteProtocolError)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["terminal_input_not_accepted", "unrecognized_error"])
async def test_write_reports_not_dispatched_only_with_explicit_proof(
    terminal_plugin_client: TerminalPluginClient, monkeypatch: pytest.MonkeyPatch, code: str,
    resource_http,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path.endswith(f"/{TERMINAL_ID}/write")
        return httpx.Response(409, json={"code": code, "error": "终端无法交付本次输入"})

    monkeypatch.setattr("app.services.infrastructure.gateway_plugin_transport.get_gateway_local_token", lambda: "test-token")
    resource_http(respond)
    expected = ResourceRequestNotDispatched if code == "terminal_input_not_accepted" else TerminalRequestError
    with pytest.raises(expected):
        await terminal_plugin_client.write_terminal(terminal_id=TERMINAL_ID, data="test", source="agent")


@pytest.mark.parametrize("observe, contract", [(False, GatewayCall.QUERY), (True, GatewayCall.WRITE)])
async def test_read_terminal_completion_ack_is_a_write(terminal_plugin_client, monkeypatch, observe, contract):
    async def read(call, path, payload):
        assert call is contract
        assert path == f"/api/terminals/{TERMINAL_ID}/read"
        assert payload.get("observe_completion", False) is observe
        return {"data": {"terminal": _terminal_record()}}

    monkeypatch.setattr(terminal_plugin_client, "_json_request", read)
    await terminal_plugin_client.read_terminal(TERMINAL_ID, observe_completion=observe)
