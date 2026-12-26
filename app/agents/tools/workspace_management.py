"""仅将具名操作交给发起窗口。目标、授权和凭据始终由工作台持有。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import UUID4, BaseModel, ConfigDict, Field, StrictBool, ValidationError

from app.agents.policy import parse_custom_tool_spec
from app.agents.policy.tool_capability import metadata_for_custom_tool
from app.services.infrastructure.client_actions import request_client_action
from app.services.infrastructure.config.state import ConfigLifecycleState

if TYPE_CHECKING:
    from app.agents.custom_tools import CustomToolFactoryContext


class WorkspaceManagement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["create_workspace", "gateway_connections", "gateway_settings",
                    "sync_providers", "sync_model_plans", "sync_agents"]


class WorkspaceReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    state: ConfigLifecycleState | Literal["opened", "cancelled", "unknown", "unavailable", "busy", "failed", "unsupported", "invalid"]
    operation_id: UUID4 | None = None
    saved: StrictBool | None = None
    imported: StrictBool | None = None
    restart_required: StrictBool | None = None
    scope: Literal["workspace", "backend"] | None = None
    fanout: Literal["unobserved", "applied", "fanout_partial"] | None = None
    credentials_missing: int | None = Field(default=None, ge=0, strict=True)


def create_workspace_management_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def invoke(action: str) -> dict:
        if context.settings_session is None or not context.invocation_context.thread_binding:
            raise ToolException("工作区管理需要在工作台当前对话中发起")
        service = context.settings_session.service
        with service.use_snapshot(service.get_active_snapshot()):
            policy = service.get_tool_policy_resolver(context.agent_id)
            metadata = metadata_for_custom_tool(parse_custom_tool_spec({"tool_id": "workspace_management"}))
            if ("workspace_management" not in service.resolve_agent_tool_policy(context.agent_id).enabled_extension_names
                    or not policy.resolve(metadata).execution_enabled):
                raise ToolException("当前 Agent 已无权操作工作区管理工具")
        result = await request_client_action("workspace_management", {"action": action})
        try:
            return WorkspaceReceipt.model_validate(result).model_dump(mode="json", exclude_none=True)
        except ValidationError:
            raise ToolException("工作区管理回执无效，结果未知，请在原窗口核对") from None

    return StructuredTool.from_function(
        coroutine=invoke, name="workspace_management", args_schema=WorkspaceManagement, handle_tool_error=True,
        description="在原窗口打开工作区创建、Gateway 连接和设置，或由本人选择目标并确认同步 Provider、模型方案或 Agent。"
                    "Create workspace, manage Gateway connections and settings, sync definitions.",
    )
