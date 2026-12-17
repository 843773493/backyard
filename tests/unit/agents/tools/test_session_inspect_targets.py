"""活动工具保留精确 Thread 地址，普通查询与显式团队查询各走其业务入口。"""

from __future__ import annotations

import pytest
from langchain_core.tools import ToolException

from app.agents.tool_invocation_context import (
    ThreadRuntimeBinding,
    ToolInvocationContext,
)
from app.agents.tools.session_messaging import create_inspect_thread_tool
from app.core.resource_uri import thread_resource_uri
from app.services.business.communication.addresses import (
    GlobalThreadAddress,
    exact_thread_address,
)
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    session_resource_uri,
)
from tests.support.communication.probe import (
    SOURCE_SESSION,
    SOURCE_THREAD,
    TARGET_SESSION,
    TARGET_THREAD,
    WORKSPACE_ID,
)

TEAM_ID = "team_" + "3" * 32
SOURCE_GATEWAY = "gateway_" + "1" * 32
TARGET_GATEWAY = "gateway_" + "2" * 32
SOURCE = GlobalThreadAddress(SOURCE_GATEWAY, WORKSPACE_ID, SOURCE_SESSION, SOURCE_THREAD)
TARGET_URI = thread_resource_uri(WORKSPACE_ID, TARGET_SESSION, TARGET_THREAD, gateway_authority=TARGET_GATEWAY)


@pytest.fixture
def inspect_invocation() -> ToolInvocationContext:
    return ToolInvocationContext(
        thread_binding=ThreadRuntimeBinding(SOURCE_SESSION, SOURCE_THREAD),
    )


@pytest.fixture
def inspect_tool(communication_probe, inspect_invocation):
    communication_probe.inspect_thread_result = {"scope": "thread"}
    communication_probe.inspect_team_result = {"scope": "team"}
    return create_inspect_thread_tool(
        session_id=SOURCE_SESSION,
        communication_service=communication_probe,
        invocation_context=inspect_invocation,
    )


async def test_inspect_forwards_qualified_thread_uri(inspect_tool, communication_probe):
    result = await inspect_tool.ainvoke({"target_thread_uri": TARGET_URI})
    assert result == {"scope": "thread"}
    operation, call = communication_probe.calls[0]
    assert operation == "inspect_thread"
    assert call["target_thread_uri"] == TARGET_URI
    assert call["thread_id"] == SOURCE_THREAD


async def test_inspect_bare_thread_uses_ordinary_lookup(inspect_tool, communication_probe):
    result = await inspect_tool.ainvoke({"target_thread_id": TARGET_THREAD})
    assert result == {"scope": "thread"}
    operation, call = communication_probe.calls[0]
    assert operation == "inspect_thread"
    assert call["target_thread_id"] == TARGET_THREAD


def test_thread_address_retains_explicit_scope_and_limits_bare_ids_to_current_session():
    local = exact_thread_address(SOURCE, target_thread_id=TARGET_THREAD, target_thread_uri=None)
    remote = exact_thread_address(SOURCE, target_thread_id=None, target_thread_uri=TARGET_URI)
    assert local == GlobalThreadAddress(SOURCE_GATEWAY, WORKSPACE_ID, SOURCE_SESSION, TARGET_THREAD)
    assert remote == GlobalThreadAddress(TARGET_GATEWAY, WORKSPACE_ID, TARGET_SESSION, TARGET_THREAD)


@pytest.mark.parametrize(("thread_id", "uri", "message"), [
    (None, None, "二选一"),
    (TARGET_THREAD, TARGET_URI, "二选一"),
    (None, session_resource_uri(WORKSPACE_ID, TARGET_SESSION), "精确指向一个 Thread"),
])
def test_thread_address_rejects_ambiguous_or_session_targets(thread_id, uri, message):
    with pytest.raises(ValueError, match=message):
        exact_thread_address(SOURCE, target_thread_id=thread_id, target_thread_uri=uri)


async def test_inspect_explicit_team_keeps_team_scoped_read(inspect_tool, communication_probe):
    await inspect_tool.ainvoke({"team_id": TEAM_ID, "target_thread_id": TARGET_THREAD})
    operation, call = communication_probe.calls[0]
    assert operation == "inspect_team"
    assert call["team_id"] == TEAM_ID


async def test_inspect_delegates_team_uri_validation_to_communication_owner(inspect_tool, communication_probe):
    communication_probe.error = ValueError("团队通信必须属于当前 Session")
    with pytest.raises(ToolException, match="当前 Session"):
        await inspect_tool.ainvoke({"team_id": TEAM_ID, "target_thread_uri": TARGET_URI})
    operation, arguments = communication_probe.calls[0]
    assert operation == "inspect_team"
    assert arguments["target_thread_uri"] == TARGET_URI


async def test_inspect_task_without_team_is_recoverable_tool_error(inspect_tool, communication_probe):
    with pytest.raises(ToolException, match="须指定 team_id"):
        await inspect_tool.ainvoke({"task_id": "task-1"})
    assert communication_probe.calls == []


async def test_tool_error_reaches_model_as_tool_result(inspect_tool, communication_probe):
    """与 adapt_agent_tool_node 一致：ToolException 转成模型可见结果，不中断整轮。"""
    tool = inspect_tool.model_copy(update={"handle_tool_error": True})
    communication_probe.error = ValueError("必须二选一提供 target_thread_id 或 target_thread_uri")
    result = await tool.ainvoke({})
    assert "二选一" in str(result)
