"""只返回本人办理的原入口，目标、授权和凭据由工作台持有。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import BaseModel, ConfigDict

from app.services.infrastructure.client_actions import client_action_required

if TYPE_CHECKING:
    from app.agents.custom_tools import CustomToolFactoryContext


class WorkspaceManagement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["create_workspace", "gateway_connections", "gateway_settings",
                    "sync_providers", "sync_model_plans", "sync_agents"]


def create_workspace_management_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def invoke(action: str) -> dict:
        if context.settings_session is None or not context.invocation_context.thread_binding:
            raise ToolException("工作区管理需要在工作台当前对话中发起")
        with context.settings_session.permissions() as allowed:
            if not allowed("workspace_management"):
                raise ToolException("当前 Agent 已无权操作工作区管理工具")
        if action == "create_workspace":
            return client_action_required("请本人选择目标及工作区目录", "主窗口的主侧栏 → 会话 → 添加工作区")
        if action == "gateway_connections":
            return client_action_required("请本人选择连接并完成身份验证", "设置 → 连接管理")
        if action == "gateway_settings":
            return client_action_required("请本人选择要管理的 Gateway 和配置来源", "设置 → 选择管理目标 → Gateway")
        category = {"sync_providers": "模型与 Provider", "sync_model_plans": "模型方案", "sync_agents": "Agent"}[action]
        return client_action_required(
            "请本人选择目标和来源，核对差异后保存。凭据需在目标端单独绑定",
            f"目标端设置 → 用户数据 → 导入配置，或 {category} → 更多操作 → 从其他位置同步…",
        )

    return StructuredTool.from_function(
        coroutine=invoke, name="workspace_management", args_schema=WorkspaceManagement, handle_tool_error=True,
        description="返回创建工作区、管理 Gateway 连接与设置、同步 Provider、模型方案或 Agent 的本人办理入口。不会打开窗口、发送或保存配置。"
                    "Create workspace, manage Gateway connections and settings, sync definitions.",
    )
