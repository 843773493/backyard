"""本地扩展控制入口；所有连接与授权状态只消费工作区连接 service。"""

from __future__ import annotations

from typing import Annotated, Literal

from backyard_plugin_sdk.request_context import get_current_request_id
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import BaseModel, ConfigDict, Field

from app.abstractions.mcp_connection_wait import (
    MCP_CONNECTION_WAIT_KIND,
    McpWaitPayload,
    mcp_wait_task_id,
)
from app.agents.custom_tools import CustomToolFactoryContext
from app.core.execution_admission_context import require_current_execution_admission
from app.core.execution_identity import get_current_gateway_id
from app.domain.background_work import BackgroundTaskDescriptor
from app.schemas.internal_v2.mcp import (
    McpConnectionRequestDTO,
    McpRegistrationRequestDTO,
    McpServiceReferenceDTO,
    McpWorkspaceTargetDTO,
)
from app.services.infrastructure.config.state import ConfigConflictError


class _ConnectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ListConnections(_ConnectionInput):
    operation: Literal["list"]
    server_id: str | None = Field(default=None, min_length=1, max_length=64)


class ConnectServer(_ConnectionInput):
    operation: Literal["connect"]
    server_id: str = Field(min_length=1, max_length=64)
    continuation: str | None = Field(default=None, min_length=1, max_length=4096, description="明确登记授权成功后继续的意图；省略时仅发起连接，不自动继续。")


class DisconnectServer(_ConnectionInput):
    operation: Literal["disconnect"]
    server_id: str = Field(min_length=1, max_length=64)


class ConnectionStatus(_ConnectionInput):
    operation: Literal["status"]
    operation_id: str = Field(min_length=1, max_length=128)
    wait_timeout_ms: int = Field(default=0, ge=0, le=5000)
    continuation: str | None = Field(default=None, min_length=1, max_length=4096, description="登记原 thread 的持久等待；成功后在原 Turn 结束后独立继续，不重放业务工具。")


class AgentServerDefinition(BaseModel):
    """只声明管理参数，私有值及 Header 不进入模型工具。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    transport: Literal["streamable_http", "plugin", "stdio"]
    enabled: bool
    display_name: str | None = None
    url: str | None = None
    service: McpServiceReferenceDTO | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    cwd: str | None = None
    env: dict[str, str] = Field(default_factory=dict, description="仅填写目标机环境引用，如 ${NAME}")


class RegistrationIntent(_ConnectionInput):
    server_id: str | None = None
    definition: AgentServerDefinition | None = None
    persistent: bool | None = None
    enabled: bool | None = None


class PreviewRegistration(RegistrationIntent):
    operation: Literal["preview"]
    action: Literal["register", "update", "unregister", "stop"]


class ChangeRegistration(RegistrationIntent):
    operation: Literal["register", "update", "unregister", "stop"]
    target: McpWorkspaceTargetDTO
    operation_id: str
    registration_id: str | None = None
    preview_id: str


ConnectionRequest = Annotated[
    ListConnections | ConnectServer | DisconnectServer | ConnectionStatus | PreviewRegistration | ChangeRegistration,
    Field(discriminator="operation"),
]


class ConnectionsInput(_ConnectionInput):
    request: ConnectionRequest


def create_connections_tool(context: CustomToolFactoryContext) -> BaseTool:
    service = context.mcp_connection_service
    if service is None:
        raise RuntimeError("connections.manage 必须注入实际工作区的连接 service")

    async def registration(request: PreviewRegistration | ChangeRegistration) -> dict[str, object]:
        target = McpWorkspaceTargetDTO(gateway_id=get_current_gateway_id(), workspace_id=service.workspace_id)
        preview = isinstance(request, PreviewRegistration)
        action = request.action if preview else request.operation
        values = request.model_dump(mode="json", exclude={"operation", "action"})
        if preview:
            values["operation_id"] = context.invocation_context.require_operation_id("mcp_registration")
            values["target"] = target.model_dump(mode="json")
            if action != "register":
                if not request.server_id:
                    raise ValueError("管理现有服务须指定 server_id")
                current, = service.list_connections(request.server_id)
                values["registration_id"] = current["registration_id"]
        else:
            if context.tool_approvals is None:
                raise PermissionError("MCP 注册操作必须由当前用户审批")
            context.tool_approvals.consume(
                "connections.manage", context.invocation_context.require_tool_call_id(),
                {"request": request.model_dump(mode="json")}, schema=ConnectionsInput,
            )
        intent = dict(values)
        enabled = intent.pop("enabled")
        if action == "update":
            if sum((enabled is not None, request.definition is not None, request.persistent is True)) != 1:
                raise ValueError("update 必须单独指定 definition、enabled 或 persistent=true")
            action = ("enable" if enabled else "disable") if enabled is not None else (
                "retain" if request.persistent else "edit"
            )
        elif enabled is not None:
            raise ValueError("只有 update 可切换自动连接")
        if action == "unregister":
            action = "remove"
        body = McpRegistrationRequestDTO.model_validate({**intent, "action": action})
        if preview:
            result = await service.registrations.preview(body, target, actor="agent")
            return {"preview": result.model_dump(mode="json"), "request": {
                **values, "operation": request.action, "preview_id": result.preview_id,
            }}
        result = await service.registrations.submit(body, target, actor="agent")
        return {
            "authorization_layer": "server", "target": target.model_dump(mode="json"),
            "registration": result.model_dump(mode="json"),
            "connection": service.list_connections(result.server_id)[0] if action != "remove" else None,
        }

    async def manage(request: ConnectionRequest) -> dict[str, object]:
        try:
            if isinstance(request, (PreviewRegistration, ChangeRegistration)):
                return await registration(request)
            if isinstance(request, ListConnections):
                return {"authorization_layer": "server", "connections": service.list_connections(request.server_id)}
            if isinstance(request, ConnectionStatus):
                operation = await service.status(request.operation_id, wait_timeout_ms=request.wait_timeout_ms)
            else:
                operation = await service.submit(McpConnectionRequestDTO(
                    operation_id=context.invocation_context.require_operation_id(f"mcp_{request.operation}"),
                    server_id=request.server_id, action=request.operation,
                ))
            result: dict[str, object] = {
                "authorization_layer": "server", "operation": operation.model_dump(mode="json"),
            }
            if operation.action == "disconnect":
                result["impact"] = "断开此工作区的共享连接会影响所有使用该 Server 的 Agent 和用户。"
            if isinstance(request, (ConnectServer, ConnectionStatus)) and request.continuation is not None:
                if operation.action != "connect":
                    raise ValueError("只有连接操作支持授权后的 continuation")
                binding = context.invocation_context.thread_binding
                if binding is None:
                    raise RuntimeError("MCP 长等待缺少匹配的精确 thread binding")
                admission = require_current_execution_admission(langgraph_thread_id=binding.thread_id)
                task_id = mcp_wait_task_id(binding.session_id, binding.thread_id, operation.operation_id)
                existing = context.background_task_registry.get_handle(binding.session_id, task_id)
                if existing is not None:
                    previous = McpWaitPayload.model_validate(existing.descriptor.payload)
                    if previous.continuation != request.continuation:
                        raise ValueError("此 thread 已为同一连接操作登记不同 continuation")
                    handle = existing
                else:
                    payload = McpWaitPayload(
                        operation_id=operation.operation_id, connection_id=operation.connection_id,
                        deadline=operation.deadline, continuation=request.continuation,
                        model_call_id=context.invocation_context.require_model_call_id(),
                        tool_call_id=context.invocation_context.require_tool_call_id(),
                        origin_job_id=admission.job_id, origin_execution_id=admission.execution_id,
                        gateway_id=get_current_gateway_id(), request_id=get_current_request_id(),
                    )
                    handle = await context.background_task_registry.spawn(
                        session_id=binding.session_id, thread_id=binding.thread_id, agent_id=context.agent_id,
                        task_id=task_id, descriptor=BackgroundTaskDescriptor(
                            kind=MCP_CONNECTION_WAIT_KIND, version=1, payload=payload.model_dump(mode="json"),
                        ),
                    )
                result["wait"] = {"task_id": handle.task_id, "status": handle.status, "thread_id": handle.thread_id,
                                  "deadline": operation.deadline, "delivery": "next_model_boundary_or_follow_up"}
            return result
        except (ConfigConflictError, LookupError, PermissionError, ValueError) as error:
            raise ToolException(str(error)) from error

    return StructuredTool.from_function(
        coroutine=manage, name="connections.manage", args_schema=ConnectionsInput,
        description="按 server_id 查询、连接或断开当前工作区的共享 MCP Server，断开影响所有使用者。按 operation_id 查询进度。仅处理 Server 访问授权，用户通过产品入口授权；已连接 Server 要求上游应用授权时，用 search_tools 查找该 Server 已发布的管理工具并经信封调用，保留其真实授权状态，无对应能力时明确报告不支持。通过 preview 预检 register、update、unregister、stop，原样提交返回的 request 并等待用户确认。默认临时注册，保留到工作区用 update 和 persistent=true。重连不代表上游应用授权，不代填凭据。",
        handle_tool_error=True,
    )
