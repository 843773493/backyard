from __future__ import annotations

from collections.abc import Mapping

from langchain_core.tools import BaseTool

from app.abstractions.communication import SessionCommunicationProtocol
from app.abstractions.session_subagent import (
    SessionSubagentProtocol,
)
from app.agents.tool_invocation_context import ToolInvocationContext
from app.agents.tools.session_messaging import (
    create_inspect_thread_tool,
    create_send_message_to_session_tool,
    create_withdraw_communication_tool,
)
from app.agents.tools.session_subagent import create_session_subagent_tool
from app.agents.tools.session_wait import (
    create_wait_for_session_tool,
)


def build_agent_collaboration_tools(
    *,
    session_id: str | None,
    agent_id: str,
    session_subagent_service: SessionSubagentProtocol,
    invocation_context: ToolInvocationContext,
    session_communication_service: SessionCommunicationProtocol | None = None,
    agents: Mapping[str, Mapping[str, object]] | None = None,
) -> list[BaseTool]:
    """构建跨 Session 协作工具；团队面板工具由独立扩展组提供。"""
    if session_communication_service is None:
        raise RuntimeError("协作工具需要唯一 SessionCommunicationService")
    return [
        create_wait_for_session_tool(
            session_id=session_id,
            communication_service=session_communication_service,
            invocation_context=invocation_context,
        ),
        create_inspect_thread_tool(
            session_id=session_id,
            communication_service=session_communication_service,
            invocation_context=invocation_context,
        ),
        create_withdraw_communication_tool(
            session_id=session_id,
            communication_service=session_communication_service,
            invocation_context=invocation_context,
        ),
        create_send_message_to_session_tool(
            sender_session_id=session_id,
            communication_service=session_communication_service,
            invocation_context=invocation_context,
        ),
        create_session_subagent_tool(
            parent_session_id=session_id,
            parent_agent_id=agent_id,
            session_subagent_service=session_subagent_service,
            invocation_context=invocation_context,
            agents=agents,
        ),
    ]
