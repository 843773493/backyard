"""在 MCP 官方内存传输中验证插件执行边界，不连接宿主桌面。"""

from __future__ import annotations

import asyncio
import importlib
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from backyard_plugin_sdk.management import PluginRuntimeIdentity
from backyard_plugin_sdk.mcp import McpInvocation
from mcp import types
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session

pytestmark = pytest.mark.unit

_WINDOW = {"pid": 71, "window_id": 81}
_ELEMENT = {**_WINDOW, "element_token": "s00000abc:3", "ui_tree_revision": 35}
_MOVE = {"scope": "desktop", "button": "none", "delivery_mode": "foreground", "x": 10, "y": 20}


@pytest.fixture
def plugin(monkeypatch):
    monkeypatch.syspath_prepend(str(Path.cwd() / "plugins/cua-driver"))
    for name in ("bridge", "driver"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    try:
        yield importlib.import_module("bridge")
    finally:
        sys.modules.pop("bridge")
        sys.modules.pop("driver")


@pytest.fixture
def invocation():
    return McpInvocation(
        contract_version=1, source_gateway_id="source", workspace_id="workspace", session_id="session",
        thread_id="thread", execution_id="execution", model_call_id="model", operation_id="operation",
        request_id="request", target_gateway_id="target", instance_id="instance", service_id="mcp",
    )


@pytest.fixture
def runtime_factory(plugin, monkeypatch):
    driver = sys.modules["driver"]
    desktop = driver.Desktop(Path.cwd() / "unused", foreground=False, shutdown=Mock())
    desktop.process = Mock(poll=Mock(return_value=None))
    fields = {name: {"type": "string"} for name in (*_ELEMENT, "session", "target", "screenshot_out_file", "app", "delivery_mode",
                            "button", "scope", "x", "y", "on_screen_only", "include_screenshot", "max_depth",
                            "max_elements", "query", "value", "text")}
    fields.update({key: {"type": "integer"} for key in ("pid", "window_id", "ui_tree_revision", "x", "y")})
    fields["scope"] = {"enum": ["desktop", "window"]}
    fields["tree_format"] = {"enum": ["both"]}
    fields["delivery_mode"] = {"enum": ["background", "foreground"]}
    tools = [
        types.Tool(name=name, inputSchema={"type": "object", "properties": fields, "required": required})
        for name, required in (("list_windows", []), ("get_window_state", ["pid"]), ("set_value", ["value"]),
                               ("type_text", ["text"]), ("click", []), ("run_steps", []))
    ]
    desktop.tools = driver._catalog(tools)
    upstream = AsyncMock()
    upstream.session.return_value = types.CallToolResult(content=[], structuredContent={
        "state": "active", "implicit": True, "expires_in_seconds": 299,
    })

    async def dispatch(request, result_type):
        if request.root.params.name == "get_session":
            assert request.root.params.arguments == {} and request.root.params.meta is None
            return await upstream.session()
        return await upstream.send_request(request, result_type)

    active = set()

    @asynccontextmanager
    async def connect():
        key = object()
        active.add(key)
        try:
            yield SimpleNamespace(send_request=dispatch)
        finally:
            active.remove(key)

    monkeypatch.setattr(desktop, "connect", connect)
    identity = PluginRuntimeIdentity(
        gateway_id="target", package_id="backyard.cua-driver", package_version="0.1.0",
        instance_scope="gateway", instance_id="instance", plugin_id="desktop",
        management_protocol_version=1, extension_contract_version=1,
    )
    service = plugin._service(desktop, identity)

    @asynccontextmanager
    async def open_runtime():
        try:
            async with create_connected_server_and_client_session(service.app) as client:
                await client.list_tools()
                yield SimpleNamespace(desktop=desktop, client=client, upstream=upstream, active=active, service=service)
        finally:
            await desktop.scope.close()
            assert not active

    return open_runtime


def _tree(snapshot="s00000abc"):
    return types.CallToolResult(content=[], structuredContent={
        **_WINDOW, "snapshot_id": snapshot, "elements": [{"element_token": snapshot + ":3"}],
        "ui_tree_revision": 35, "tree_markdown": "[1] fake",
    })


def _assert_denied(result, reason):
    block, = result.content
    assert result.isError and reason in block.text


async def test_observations_are_local_to_connection_execution_and_latest_snapshot(runtime_factory, invocation):
    async with runtime_factory() as runtime:
        client = runtime.client
        upstream = runtime.upstream
        with pytest.raises(McpError, match="身份"):
            await client.call_tool("list_windows", {})
        with pytest.raises(McpError, match="实例"):
            await client.call_tool("list_windows", {}, meta=invocation.model_copy(update={"instance_id": "old"}).metadata())
        assert not runtime.active
        upstream.send_request.return_value = _tree()
        result = await client.call_tool("get_window_state", _WINDOW, meta=invocation.metadata())
        assert "s00000abc:3" in result.content[-1].text
        params = upstream.send_request.await_args.args[0].root.params
        assert params.arguments == {**_WINDOW, "tree_format": "both"}
        assert params.meta is None
        async with create_connected_server_and_client_session(runtime.service.app) as other:
            _assert_denied(await other.call_tool("click", _ELEMENT, meta=invocation.metadata()), "最新观察")
        for field in ("source_gateway_id", "workspace_id", "session_id", "thread_id", "execution_id"):
            _assert_denied(await client.call_tool("click", _ELEMENT, meta=invocation.model_copy(update={field: "other"}).metadata()), "最新观察")
        for change in ({"pid": 72}, {"window_id": 91}, {"ui_tree_revision": 36}, {"element_token": "s00000abc:1"}):
            _assert_denied(await client.call_tool("click", _ELEMENT | change, meta=invocation.metadata()), "最新观察")
        upstream.send_request.assert_awaited_once()
        upstream.send_request.return_value = types.CallToolResult(content=[], structuredContent={"effect": "unverifiable"})
        result = await client.call_tool("click", _ELEMENT, meta=invocation.model_copy(update={"model_call_id": "next"}).metadata())
        assert result.structuredContent == {"effect": "unverifiable"}
        assert "unverifiable" in result.content[-1].text
        assert upstream.send_request.await_args.args[0].root.params.arguments == {**_ELEMENT, "delivery_mode": "background"}
        upstream.send_request.return_value = _tree("s00000abd")
        await client.call_tool("get_window_state", _WINDOW, meta=invocation.metadata())
        _assert_denied(await client.call_tool("click", _ELEMENT, meta=invocation.metadata()), "最新观察")
        assert upstream.send_request.await_count == 3


async def test_observation_deadline_cannot_be_renewed_by_approval(runtime_factory, invocation, monkeypatch):
    async with runtime_factory() as runtime:
        clock = Mock(return_value=120)
        monkeypatch.setattr(sys.modules["driver"], "monotonic", clock)
        runtime.upstream.send_request.return_value = _tree()
        status = runtime.upstream.session.return_value.structuredContent
        status["expires_in_seconds"] = 17
        call = runtime.client.call_tool
        await call("get_window_state", _WINDOW, meta=invocation.metadata())
        clock.return_value = 137
        _assert_denied(await call("click", _ELEMENT, meta=invocation.metadata()), "观察已过期")
        runtime.upstream.session.assert_awaited_once()
        runtime.upstream.send_request.assert_awaited_once()
        del status["expires_in_seconds"]
        with pytest.raises(McpError, match="有效期"):
            await call("get_window_state", _WINDOW, meta=invocation.metadata())
        _assert_denied(await call("click", _ELEMENT, meta=invocation.metadata()), "最新观察")
        assert runtime.upstream.send_request.await_count == 2


async def test_partial_input_keeps_driver_receipt_without_retry(runtime_factory, invocation):
    async with runtime_factory() as runtime:
        receipt = {"effect": "partial", "inserted": 2}
        reason = "输入中断，已写入前两个字符"
        runtime.upstream.send_request.side_effect = [
            _tree(),
            types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=reason)],
                                 structuredContent=receipt),
        ]
        await runtime.client.call_tool("get_window_state", _WINDOW, meta=invocation.metadata())
        result = await runtime.client.call_tool("type_text", {**_ELEMENT, "text": "abcd"},
            meta=invocation.model_copy(update={"operation_id": "input"}).metadata())
        assert result.isError and result.structuredContent == receipt
        assert [item.text for item in result.content] == [reason, "effect: partial"]
        assert runtime.upstream.send_request.await_count == 2
        assert runtime.upstream.send_request.await_args.args[0].root.params.arguments["delivery_mode"] == "background"


async def test_out_of_order_observations_never_transfer_between_threads(runtime_factory, invocation):
    async with runtime_factory() as runtime, asyncio.timeout(10):
        first, resume = asyncio.Event(), asyncio.Event()
        fork = invocation.model_copy(update={"thread_id": "fork", "operation_id": "fork-operation"})

        async def observe(request, result_type):
            assert request.root.params.meta is None
            if first.is_set():
                return _tree("s00000abd")
            first.set()
            await resume.wait()
            return _tree()

        runtime.upstream.send_request.side_effect = observe
        call = runtime.client.call_tool
        original = asyncio.create_task(call("get_window_state", _WINDOW, meta=invocation.metadata()))
        try:
            await first.wait()
            later = await call("get_window_state", _WINDOW, meta=fork.metadata())
            assert later.structuredContent["snapshot_id"] == "s00000abd"
        finally:
            resume.set()
            earlier = await original
        assert earlier.structuredContent["snapshot_id"] == "s00000abc" and len(runtime.active) == 2
        other = {**_ELEMENT, "element_token": "s00000abd:3"}
        for owner, foreign in ((fork, _ELEMENT), (invocation, other)):
            _assert_denied(await call("click", foreign, meta=owner.metadata()), "最新观察")
        assert runtime.upstream.send_request.await_count == 2
        runtime.upstream.send_request.side_effect = None
        runtime.upstream.send_request.return_value = types.CallToolResult(content=[])
        for owner, element in ((fork, other), (invocation, _ELEMENT)):
            await call("click", element, meta=owner.metadata())
        assert runtime.upstream.send_request.await_count == 4


async def test_expired_snapshot_and_late_release_do_not_retire_sibling(runtime_factory, invocation):
    async with runtime_factory() as runtime:
        sibling = invocation.model_copy(update={"execution_id": "other", "thread_id": "other-thread"})
        another = {**_WINDOW, "window_id": 82}
        invalidation = _tree("s00000def")
        invalidation.structuredContent.update({**another, "invalidated_snapshot_ids": ["s00000abc"]})
        runtime.upstream.send_request.side_effect = [
            _tree(), _tree("s00000abd"), invalidation, types.CallToolResult(content=[]),
        ]
        client = runtime.client
        await client.call_tool("get_window_state", _WINDOW, meta=invocation.metadata())
        await client.call_tool("get_window_state", _WINDOW, meta=sibling.metadata())
        await client.call_tool("get_window_state", another, meta=invocation.metadata())
        _assert_denied(await client.call_tool("click", _ELEMENT, meta=invocation.metadata()), "最新观察")
        assert runtime.upstream.send_request.await_count == 3
        params = types.RequestParams.model_validate({"_meta": invocation.metadata(release=True)})
        for _ in range(2):
            await client.send_request(types.ClientRequest(types.PingRequest(params=params)), types.EmptyResult)
        assert len(runtime.active) == 1
        await client.call_tool("click", {**_ELEMENT, "element_token": "s00000abd:3"}, meta=sibling.metadata())
        assert runtime.upstream.send_request.await_count == 4


async def test_tool_policy_release_and_lost_response(runtime_factory, invocation):
    async with runtime_factory() as runtime:
        client = runtime.client
        upstream = runtime.upstream
        for name, args in (
            ("get_window_state", {**_WINDOW, "screenshot_out_file": "arbitrary"}),
            ("list_windows", {"session": "forged"}), ("click", {**_ELEMENT, "x": 10, "y": 20}),
            ("click", {**_ELEMENT, "target": {"kind": "desktop"}}),
        ):
            with pytest.raises(McpError):
                await client.call_tool(name, args, meta=invocation.metadata())
        for name, args in (
            ("click", _MOVE), ("drag", {}), ("press_key", {}),
            ("click", {**_ELEMENT, "delivery_mode": "foreground"}), ("run_steps", {"foreground_fallback": True}),
            ("bring_to_front", _WINDOW), ("click", {**_ELEMENT, "foreground_fallback": True}),
            ("type_text", {**_ELEMENT, "text": "x", "delivery_mode": "foreground"}),
        ):
            _assert_denied(await client.call_tool(name, args, meta=invocation.metadata()), "目标电脑已关闭")
        runtime.desktop.foreground = True
        for extra in ({"button": "left"}, {"delivery_mode": "background"}, {"pid": 3}, {"session": "forged"}):
            with pytest.raises(McpError):
                await client.call_tool("click", _MOVE | extra, meta=invocation.metadata())
        upstream.send_request.assert_not_awaited()
        upstream.send_request.return_value = _tree()
        new = invocation.model_copy(update={"execution_id": "next"})
        await asyncio.gather(*(client.call_tool("get_window_state", _WINDOW, meta=item.metadata()) for item in (invocation, new)))
        assert len(runtime.active) == 2
        params = types.RequestParams.model_validate({"_meta": invocation.metadata(release=True)})
        for _ in range(2):
            await client.send_request(types.ClientRequest(types.PingRequest(params=params)), types.EmptyResult)
            assert len(runtime.active) == 1
        upstream.send_request.side_effect = BrokenPipeError()
        for args in (_ELEMENT, _MOVE):
            with pytest.raises(McpError) as caught:
                await client.call_tool("click", args, meta=new.metadata())
            assert caught.value.error.code == types.CONNECTION_CLOSED
        assert upstream.send_request.await_count == 4


def test_environment_never_forwards_host_controls(plugin, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":555")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/unused")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    for key in ("CI", "BACKYARD_PLUGIN_PARAMETERS", "BACKYARD_RUNTIME_CONTROL_TOKEN", "HTTP_PROXY", "CUA_LOG"):
        monkeypatch.setenv(key, "private")
    env = sys.modules["driver"]._environment(Path.cwd())
    assert "private" not in env.values()
    assert env["CUA_DRIVER_MCP_ENVELOPES"] == "1"
    assert env["CUA_DRIVER_RS_TELEMETRY_ENABLED"] == env["CUA_DRIVER_RS_UPDATE_CHECK"] == "false"
    monkeypatch.delenv("DISPLAY")
    with pytest.raises(RuntimeError, match="X11"):
        sys.modules["driver"]._environment(Path.cwd())


async def test_concurrent_preparation_starts_one_driver(plugin, monkeypatch):
    driver = sys.modules["driver"]
    desktop = driver.Desktop(Path.cwd() / "unused", foreground=False, shutdown=Mock())
    entered, resume = asyncio.Event(), asyncio.Event()
    process = Mock(poll=Mock(return_value=None))
    client = AsyncMock()
    client.list_tools.return_value = types.ListToolsResult(tools=[])

    async def launch(scope, mode, *args):
        assert scope is desktop.scope and mode == "serve"
        entered.set()
        await resume.wait()
        desktop.endpoint = str(desktop.home / "test.sock")
        Path(desktop.endpoint).touch()
        return process

    @asynccontextmanager
    async def connect():
        yield client

    spawn = AsyncMock(side_effect=launch)
    monkeypatch.setattr(driver, "_environment", lambda home: {})
    monkeypatch.setattr(driver, "_catalog", lambda tools: {"list_windows": Mock()})
    monkeypatch.setattr(desktop, "_spawn", spawn)
    monkeypatch.setattr(desktop, "_watch", asyncio.Event().wait)
    monkeypatch.setattr(desktop, "connect", connect)
    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(desktop.prepare())
            await entered.wait()
            group.create_task(desktop.prepare())
            await asyncio.sleep(0)
            resume.set()
        spawn.assert_awaited_once()
        client.list_tools.assert_awaited_once()
        desktop.shutdown.assert_not_called()
    finally:
        await desktop.scope.close()
    assert not desktop.home.exists()


async def test_foreground_shutdown_fences_undelivered_action(runtime_factory, invocation):
    async with runtime_factory() as runtime:
        runtime.desktop.foreground = True
        sent, finish = asyncio.Event(), asyncio.Event()

        async def deliver(*args):
            sent.set()
            await finish.wait()
            return types.CallToolResult(content=[])

        runtime.upstream.send_request.side_effect = deliver
        async with asyncio.TaskGroup() as group:
            first = group.create_task(runtime.client.call_tool("click", _MOVE, meta=invocation.metadata()))
            await sent.wait()
            runtime.desktop.accepting = False
            finish.set()
        assert not first.result().isError
        following = invocation.model_copy(update={"operation_id": "after-close"})
        with pytest.raises(McpError) as caught:
            await runtime.client.call_tool("click", _MOVE, meta=following.metadata())
        assert caught.value.error.code == types.CONNECTION_CLOSED
        runtime.upstream.send_request.assert_awaited_once()
