"""记忆工具复用 Workspace 已绑定的业务入口。"""

from typing import Literal

from langchain_core.tools import BaseTool, tool

from app.agents.custom_tools import CustomToolFactoryContext
from app.agents.tool_invocation_context import ThreadRuntimeBinding
from app.services.business.agent_memory_service import (
    MEMORY_EXTRACT_TOOL,
    MEMORY_MANAGE_TOOL,
    AgentMemoryService,
)


def _thread_service(context: CustomToolFactoryContext) -> tuple[ThreadRuntimeBinding, AgentMemoryService]:
    owner = context.invocation_context.thread_binding
    if owner is None or context.agent_memory_service is None:
        raise RuntimeError("记忆工具需要 Workspace 内已绑定的真实 Thread")
    return owner, context.agent_memory_service


def create_extract_thread_memory_tool(context: CustomToolFactoryContext) -> BaseTool:
    @tool(MEMORY_EXTRACT_TOOL)
    async def extract_thread_memory() -> dict[str, object]:
        """用户明确要求提炼长期记忆时，用当前线程的近期对话提取工作区记忆。"""
        owner, memory = _thread_service(context)
        with context.invocation_context.observe_wait(90):
            return await memory.extract(
                owner.session_id, owner.thread_id, agent_id=context.agent_id,
            )

    return extract_thread_memory


def create_read_memory_tool(context: CustomToolFactoryContext) -> BaseTool:
    @tool("read_memory")
    async def read_memory(memory_id: str | None = None) -> dict[str, object]:
        """读取当前受众的一条稳定身份记忆。省略身份时列出当前有界记忆视图。"""
        _, memory = _thread_service(context)
        return await memory.read(memory_id)

    return read_memory


def create_manage_memory_tool(context: CustomToolFactoryContext) -> BaseTool:
    @tool(MEMORY_MANAGE_TOOL)
    async def manage_memory(
        action: Literal["create", "update", "delete"], memory_id: str | None = None, text: str | None = None,
        audience: Literal["workspace", "home"] | None = None,
    ) -> dict[str, object]:
        """按用户确认创建、更正或撤回记忆。仅创建可选受众，缺省为当前工作区。不得用手工创建发布历史提取结果。"""
        owner, memory = _thread_service(context)
        return await memory.manage(
            owner.session_id, owner.thread_id, agent_id=context.agent_id,
            action=action, memory_id=memory_id, text=text, audience=audience,
        )

    return manage_memory
