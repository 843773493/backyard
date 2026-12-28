"""真实 SDK 读循环关闭必须结清并发请求，不能遗留无限等待者。"""

import asyncio

import anyio
import pytest
from mcp import types
from mcp.shared.message import SessionMessage

from app.services.infrastructure.mcp.invocation import CancellableMcpClientSession


@pytest.fixture
def transport_streams():
    incoming, read = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    write, outgoing = anyio.create_memory_object_stream[SessionMessage](0)
    return incoming, read, write, outgoing


async def test_sdk_shutdown_releases_all_pending_requests(transport_streams) -> None:
    incoming, read, write, outgoing = transport_streams
    requests: list[asyncio.Task] = []
    async with incoming, outgoing:
        async with CancellableMcpClientSession(read, write) as session:
            requests = [asyncio.create_task(session.list_tools()), asyncio.create_task(session.call_tool("probe", {}))]
            sent = [await outgoing.receive(), await outgoing.receive()]
            assert {message.message.root.method for message in sent} == {"tools/list", "tools/call"}
            assert len(session._response_streams) == 2
        results = await asyncio.wait_for(asyncio.gather(*requests, return_exceptions=True), 1)
    assert all(isinstance(result, anyio.EndOfStream) for result in results), results
    assert not session._response_streams


async def test_shutdown_keeps_an_already_buffered_result(transport_streams) -> None:
    incoming, read, write, outgoing = transport_streams
    async with incoming, outgoing:
        async with CancellableMcpClientSession(read, write) as session:
            request = asyncio.create_task(session.list_tools())
            message = await outgoing.receive()
            assert isinstance(message.message.root, types.JSONRPCRequest)
            # 将 SDK 已解析的真实结果放入它自己的响应通道，再取消读循环。
            session._response_streams[message.message.root.id].send_nowait(types.JSONRPCResponse(
                jsonrpc="2.0", id=message.message.root.id, result={"tools": []},
            ))
        result = await asyncio.wait_for(request, 1)
    assert result.tools == []


@pytest.mark.parametrize("rejected", [False, True])
async def test_execution_release_during_shutdown(transport_streams, monkeypatch, rejected) -> None:
    from unittest.mock import Mock

    from backyard_plugin_sdk.lifecycle import LifetimeScope
    from backyard_plugin_sdk.request_context import (
        reset_current_request_id,
        set_current_request_id,
    )
    from langchain_core.tools import BaseTool
    from mcp.shared.exceptions import McpError

    from app.services.infrastructure.mcp.invocation import (
        ExtensionExecutionTarget,
        McpExecutionOwner,
        McpResourceUse,
        extension_execution_scope,
        invocation_metadata,
    )
    from app.services.infrastructure.mcp.tool_definitions import PluginToolSource

    monkeypatch.setenv("BACKYARD_GATEWAY_ID", "entry")
    source = PluginToolSource("target", "backyard.cua-driver", "desktop", "1.0.0", "a" * 64, "mcp", None, 1, "instance")
    scope = LifetimeScope("turn")
    execution = ExtensionExecutionTarget(
        tool=Mock(spec=BaseTool), owner=McpExecutionOwner("turn", scope),
        use=McpResourceUse("holder", "operation", "session", "thread", "model"),
    )
    incoming, read, write, outgoing = transport_streams
    async with incoming, outgoing:
        async with CancellableMcpClientSession(read, write) as session:
            token = set_current_request_id("request")
            try:
                with extension_execution_scope(execution):
                    invocation_metadata(session, source, "workspace")
            finally:
                reset_current_request_id(token)
            closing = asyncio.create_task(scope.close())
            ping = (await outgoing.receive()).message.root
            assert ping.method == "ping"
            if rejected:
                session._response_streams[ping.id].send_nowait(types.JSONRPCError(
                    jsonrpc="2.0", id=ping.id, error=types.ErrorData(code=-32602, message="释放身份不匹配"),
                ))
        assert session.closed and not execution.result_confirmed
        if rejected:
            with pytest.raises(ExceptionGroup) as failure:
                await asyncio.wait_for(closing, 1)
            assert isinstance(failure.value.exceptions[0].__cause__, McpError)
        else:
            await asyncio.wait_for(closing, 1)
