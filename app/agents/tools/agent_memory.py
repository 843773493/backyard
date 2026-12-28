"""记忆工具复用 Workspace 已绑定的业务入口。"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Annotated

from langchain_core.messages import AIMessage, ToolCall
from langchain_core.tools import BaseTool, ToolException, tool
from pydantic import Field

from app.abstractions.session_context import WorkspaceSessionContextAccessError
from app.core.execution_admission_context import require_current_execution_admission
from app.core.failures import execution_failure_message
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.identity.tool_call_identity import (
    provider_tool_call_id,
    software_tool_operation_id,
)
from app.schemas.internal_v2.agent_memory import MemoryId, MemoryMutation, MemoryTarget
from app.services.business.agent_memory_service import (
    MEMORY_EXTRACT_TOOL,
    MEMORY_MANAGE_TOOL,
    AgentMemoryService,
)
from app.services.infrastructure.gateway_session_context_client import (
    GatewayMemoryError,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)

if TYPE_CHECKING:
    from app.agents.custom_tools import CustomToolFactoryContext
    from app.agents.tool_invocation_context import ThreadRuntimeBinding


class ManageMemoryInput(MemoryMutation):
    target: MemoryTarget | None = None


def _thread_service(context: CustomToolFactoryContext) -> tuple[ThreadRuntimeBinding, AgentMemoryService]:
    owner = context.invocation_context.thread_binding
    if owner is None or context.agent_memory_service is None:
        raise RuntimeError("记忆工具需要 Workspace 内已绑定的真实 Thread")
    admission = require_current_execution_admission(langgraph_thread_id=owner.thread_id)
    if admission.session_id != owner.session_id:
        raise PermissionError("记忆工具与当前执行不属于同一会话")
    return owner, context.agent_memory_service


def _failure(error: Exception, stage: str, operation_id: str | None = None) -> ToolException:
    details = {"status": "error", "message": execution_failure_message(error), "stage": stage, "reason": type(error).__name__}
    if operation_id:
        details["operation_id"] = operation_id
    if isinstance(error, GatewayMemoryError):
        details.update(reason=error.reason, stage=error.stage, request_id=error.request_id, status_code=error.status_code)
    return ToolException(json.dumps(details, ensure_ascii=False))


async def review_memory_write(
    service: AgentMemoryService, agent_id: str, assistant: AIMessage, call: ToolCall,
) -> str:
    """审批和执行沿同一次模型调用查找原路由。审批恢复时仍展示首次冻结的库。"""
    admission = require_current_execution_admission()
    model_call_id = LangChainMessageCodec().model_call_id(assistant)
    if not model_call_id or not call["id"]:
        raise RuntimeError("记忆审批缺少原模型或工具调用身份")
    identity = ItemProjectionIdentity(projection_message_id=assistant.id, model_call_id=model_call_id)
    operation_id = software_tool_operation_id(
        MEMORY_MANAGE_TOOL, admission.session_id, admission.thread_id, model_call_id,
        provider_tool_call_id(identity, call["id"]),
    )
    try:
        arguments = dict(call["args"])
        raw_target = arguments.pop("target", None)
        target = MemoryTarget.model_validate(raw_target) if raw_target is not None else None
        payload = MemoryMutation.model_validate(arguments)
        payload.validate_target(target)
        _, route = await service.prepare_write(operation_id=operation_id, agent_id=agent_id, payload=payload, target=target)
    except (ValueError, KeyError, PermissionError, WorkspaceSessionContextAccessError) as error:
        raise _failure(error, "approval", operation_id) from error
    return json.dumps({
        "target": route.target.model_dump(mode="json"), "audience": route.target.audience,
        **payload.model_dump(mode="json", exclude_none=True),
    }, ensure_ascii=False)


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
        memory_id: MemoryId | None = None, target: MemoryTarget | None = None,
        write_operation_id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")] | None = None,
    ) -> dict[str, object]:
        """默认读取当前项目和已启用的个人记忆。传 target 只读指定库。单条读取传回原 target 和 memory_id。核验写入只传 write_operation_id。"""
        _, memory = _thread_service(context)
        try:
            if write_operation_id is not None:
                if target is not None or memory_id is not None:
                    raise ValueError("核验写入回执只接受 write_operation_id，目标沿原操作冻结路由")
                return await memory.reconcile_write(write_operation_id)
            if memory_id is not None and target is None:
                raise ValueError("读取单条记忆需要查询结果中的原记忆库 target")
            return await memory.read_target(memory_id, target)
        except (ValueError, KeyError, PermissionError, WorkspaceSessionContextAccessError) as error:
            raise _failure(error, "read", write_operation_id) from error

    read_memory.handle_tool_error = True
    return read_memory


def create_manage_memory_tool(context: CustomToolFactoryContext) -> BaseTool:
    @tool(MEMORY_MANAGE_TOOL, args_schema=ManageMemoryInput)
    async def manage_memory(target: MemoryTarget | None = None, **arguments: object) -> dict[str, object]:
        """按当前权限维护记忆。创建默认写当前或指定项目，home 写默认或指定 Gateway 个人库。更正与撤回须传回原 target、memory_id 和条目 version 作为 expected_version。"""
        owner, memory = _thread_service(context)
        operation_id = context.invocation_context.require_operation_id(MEMORY_MANAGE_TOOL)
        try:
            payload = MemoryMutation.model_validate(arguments)
            payload.validate_target(target)
            return await memory.manage(
                owner.session_id, owner.thread_id, agent_id=context.agent_id,
                operation_id=operation_id, payload=payload, target=target,
            )
        except (ValueError, KeyError, PermissionError, WorkspaceSessionContextAccessError) as error:
            raise _failure(error, "write", operation_id) from error

    manage_memory.handle_tool_error = True
    return manage_memory
