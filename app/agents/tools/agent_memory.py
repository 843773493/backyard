"""记忆工具复用 Workspace 已绑定的业务入口。"""

from typing import Literal

from langchain_core.tools import BaseTool, ToolException, tool

from app.abstractions.session_context import WorkspaceSessionContextAccessError
from app.agents.custom_tools import CustomToolFactoryContext
from app.agents.tool_invocation_context import ThreadRuntimeBinding
from app.schemas.internal_v2.agent_memory import MemoryMutation, MemoryTarget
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
    async def read_memory(
        memory_id: str | None = None, target: MemoryTarget | None = None, write_operation_id: str | None = None,
    ) -> dict[str, object]:
        """读取目标记忆。省略 target 使用当前工作区。写入结果未知时，只传原 write_operation_id 核验回执。"""
        _, memory = _thread_service(context)
        try:
            if write_operation_id is not None:
                if target is not None or memory_id is not None:
                    raise ToolException("核验写入回执只接受 write_operation_id，目标沿原操作冻结路由")
                return await memory.reconcile_write(write_operation_id)
            return await memory.read_target(memory_id, target)
        except (KeyError, WorkspaceSessionContextAccessError) as error:
            raise ToolException(str(error)) from error

    read_memory.handle_tool_error = True
    return read_memory


def create_manage_memory_tool(context: CustomToolFactoryContext) -> BaseTool:
    @tool(MEMORY_MANAGE_TOOL)
    async def manage_memory(
        action: Literal["create", "update", "delete"], memory_id: str | None = None, text: str | None = None,
        audience: Literal["workspace", "home"] | None = None,
        target: MemoryTarget | None = None,
    ) -> dict[str, object]:
        """按用户确认维护目标记忆。省略 target 使用发起工作区，home 是目标所属 Home。仅创建可指定受众。"""
        owner, memory = _thread_service(context)
        try:
            return await memory.manage(
                owner.session_id, owner.thread_id, agent_id=context.agent_id,
                operation_id=context.invocation_context.require_operation_id(MEMORY_MANAGE_TOOL),
                payload=MemoryMutation(action=action, memory_id=memory_id, text=text, audience=audience),
                target=target,
            )
        except (ValueError, KeyError, WorkspaceSessionContextAccessError) as error:
            raise ToolException(str(error)) from error

    manage_memory.handle_tool_error = True
    return manage_memory
