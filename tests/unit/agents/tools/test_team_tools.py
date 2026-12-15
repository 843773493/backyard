from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agents.builtin_tool_registry import TEAM_TOOL_FACTORIES
from app.agents.custom_tools import CustomToolFactoryContext, build_custom_tools
from app.agents.policy import (
    DIRECT_AGENT_COLLABORATION_TOOL_NAMES,
    resolve_agent_custom_tool_specs,
)
from app.agents.tool_invocation_context import ToolInvocationContext
from app.agents.tools.collaboration import build_agent_collaboration_tools


@pytest.fixture
def team_tools(communication_probe):
    context = CustomToolFactoryContext(
        agent_id="default", sender_agent_id="default", workspace_root=MagicMock(),
        background_task_registry=MagicMock(), background_message_bus=MagicMock(),
        job_event_bus=MagicMock(), job_service=None, session_context_query_service=MagicMock(),
        workspace_session_context_client=MagicMock(), session_orchestrator=MagicMock(),
        config_service=MagicMock(), browser_resource_owner=MagicMock(),
        terminal_resource_owner=MagicMock(), team_service=MagicMock(),
        session_communication_service=communication_probe, invocation_context=ToolInvocationContext(),
    )
    specs = [spec for spec in resolve_agent_custom_tool_specs([]) if spec.name in TEAM_TOOL_FACTORIES]
    return build_custom_tools(specs, context=context)


def test_agent_collaboration_group_collects_cross_session_tools(communication_probe, ):
    tools = build_agent_collaboration_tools(
        session_id="ses_current",
        agent_id="default",
        session_subagent_service=MagicMock(),
        invocation_context=ToolInvocationContext(),
        session_communication_service=communication_probe,
    )

    assert {tool.name for tool in tools} == set(
        DIRECT_AGENT_COLLABORATION_TOOL_NAMES
    )


def test_default_team_tool_group_exposes_board_and_session_reuse_operations(team_tools):
    tools = team_tools

    assert [tool.name for tool in tools] == [
        "create_team",
        "list_my_teams",
        "get_team_board",
        "create_team_member",
        "assign_team_task",
        "update_team_task",
        "control_team_task",
        "send_message_to_team",
    ]
    schemas = {tool.name: tool.args for tool in tools}
    assert "startup_prompt" in schemas["create_team_member"]
    assert "session_id" not in schemas["create_team_member"]
    assert "attach_team_session" not in schemas
    assert schemas["assign_team_task"]["cycle"]["minimum"] == 1
    create_member = next(tool for tool in tools if tool.name == "create_team_member")
    assert "runtime" not in create_member.get_input_schema().model_fields
    assert "禁止阻塞轮询等待" in create_member.description
    assign_task = next(tool for tool in tools if tool.name == "assign_team_task")
    assert "不要阻塞轮询" in assign_task.description
    assert schemas["update_team_task"]["team_id"]["pattern"] == r"^team_[0-9a-f]{32}$"


def test_invalid_team_id_is_returned_to_model_as_a_schema_error(team_tools) -> None:
    class _ToolBindingFakeModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, *, tool_choice=None, **kwargs):
            return self

    tools = team_tools
    model = _ToolBindingFakeModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "update_team_task",
                        "args": {
                            "team_id": "x",
                            "task_id": "task_1",
                            "status": "completed",
                            "summary": "已完成",
                        },
                        "id": "call-invalid-team-id",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="已跳过无效团队调用并完成报告。"),
        ]
    )
    agent = create_agent(model, tools=tools)

    result = agent.invoke({"messages": [HumanMessage(content="完成任务")]})

    tool_message = next(
        message
        for message in result["messages"]
        if isinstance(message, ToolMessage)
    )
    assert tool_message.status == "error"
    assert tool_message.tool_call_id == "call-invalid-team-id"
    assert "team_id" in tool_message.content
    assert result["messages"][-1].content == "已跳过无效团队调用并完成报告。"
