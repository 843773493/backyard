"""inspect_thread_activity 的目标解析：成员线程可省略 team_id，参数错误必须可恢复。

覆盖用户可直达的两类调用：只给 target_thread_id（同 Session 成员线程），以及
target_session_id=当前会话 + target_thread_id；两者都由 owner 解析唯一团队。
"""

from __future__ import annotations

import pytest
from langchain_core.tools import ToolException

from app.agents.tool_invocation_context import ThreadRuntimeBinding, ToolInvocationContext
from app.agents.tools.session_messaging import create_inspect_thread_tool
from tests.support.communication.probe import (
    SOURCE_SESSION,
    SOURCE_THREAD,
    TARGET_SESSION,
    TARGET_THREAD,
)

TEAM_ID = "team_" + "3" * 32


@pytest.fixture
def inspect_invocation() -> ToolInvocationContext:
    return ToolInvocationContext(
        thread_binding=ThreadRuntimeBinding(SOURCE_SESSION, SOURCE_THREAD),
    )


@pytest.fixture
def inspect_tool(communication_probe, inspect_invocation):
    communication_probe.inspect_thread_result = {"scope": "session-main"}
    communication_probe.inspect_team_result = {"scope": "team"}
    return create_inspect_thread_tool(
        session_id=SOURCE_SESSION,
        communication_service=communication_probe,
        invocation_context=inspect_invocation,
        include_team_tools=True,
    )


async def test_inspect_session_target_reads_main_thread(inspect_tool, communication_probe):
    result = await inspect_tool.ainvoke({"target_session_id": TARGET_SESSION})
    assert result == {"scope": "session-main"}
    operation, call = communication_probe.calls[0]
    assert operation == "inspect_thread"
    assert call["target_session_id"] == TARGET_SESSION
    assert call["thread_id"] == SOURCE_THREAD


async def test_inspect_member_thread_without_team_id_resolves_team(inspect_tool, communication_probe):
    result = await inspect_tool.ainvoke({"target_thread_id": TARGET_THREAD})
    assert result == {"scope": "team"}
    operation, call = communication_probe.calls[0]
    assert operation == "inspect_team"
    assert call["team_id"] is None
    assert call["target_thread_id"] == TARGET_THREAD


async def test_inspect_member_thread_with_current_session_has_same_semantics(
    inspect_tool, communication_probe,
):
    result = await inspect_tool.ainvoke({
        "target_session_id": SOURCE_SESSION, "target_thread_id": TARGET_THREAD,
    })
    assert result == {"scope": "team"}
    operation, call = communication_probe.calls[0]
    assert operation == "inspect_team"
    assert call["team_id"] is None
    assert call["target_thread_id"] == TARGET_THREAD


async def test_inspect_explicit_team_keeps_team_scoped_read(inspect_tool, communication_probe):
    await inspect_tool.ainvoke({"team_id": TEAM_ID, "target_thread_id": TARGET_THREAD})
    operation, call = communication_probe.calls[0]
    assert operation == "inspect_team"
    assert call["team_id"] == TEAM_ID


@pytest.mark.parametrize(
    "arguments, message",
    [
        ({"target_session_id": TARGET_SESSION, "target_thread_id": TARGET_THREAD}, "只支持当前 Session"),
        ({"team_id": TEAM_ID, "target_session_id": SOURCE_SESSION}, "不接受 target_session_id"),
        ({}, "活动查询缺少目标"),
    ],
)
async def test_inspect_invalid_arguments_are_recoverable_tool_errors(
    inspect_tool, communication_probe, arguments, message,
):
    with pytest.raises(ToolException, match=message):
        await inspect_tool.ainvoke(arguments)
    assert communication_probe.calls == []


async def test_inspect_member_thread_requires_team_tools(communication_probe, inspect_invocation):
    tool = create_inspect_thread_tool(
        session_id=SOURCE_SESSION,
        communication_service=communication_probe,
        invocation_context=inspect_invocation,
        include_team_tools=False,
    )
    with pytest.raises(ToolException, match="启用团队协作"):
        await tool.ainvoke({"target_thread_id": TARGET_THREAD})
    assert communication_probe.calls == []


async def test_tool_error_reaches_model_as_tool_result(inspect_tool, communication_probe):
    """与 adapt_agent_tool_node 一致：ToolException 转成模型可见结果，不中断整轮。"""
    tool = inspect_tool.model_copy(update={"handle_tool_error": True})
    result = await tool.ainvoke({})
    assert "活动查询缺少目标" in str(result)
    assert communication_probe.calls == []
