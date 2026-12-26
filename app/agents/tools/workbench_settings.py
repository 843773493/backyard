"""只向用户原先发起消息的窗口请求具名偏好和安装更新。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from app.agents.policy import parse_custom_tool_spec
from app.agents.policy.tool_capability import metadata_for_custom_tool
from app.services.infrastructure.client_actions import request_client_action

if TYPE_CHECKING:
    from app.agents.custom_tools import CustomToolFactoryContext


class WorkbenchSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["read", "set", "update_status", "check_update", "prepare_update",
                    "search_packages", "install_package", "enable_plugin"]
    query: str | None = Field(default=None, max_length=128)
    digest: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")
    plugin_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    setting: Literal["theme", "font_size", "word_wrap", "notifications", "sound"] | None = None
    value: StrictBool | StrictInt | str | None = Field(default=None)


def create_workbench_settings_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def invoke(**args: object) -> dict:
        request = WorkbenchSettings.model_validate(args)
        payload = request.model_dump(exclude_none=True)
        if request.action == "search_packages":
            if payload.keys() - {"action", "query"}:
                raise ToolException("查找只接受 query")
        elif request.action in ("install_package", "enable_plugin"):
            required = {"action", "digest"}
            if request.action == "enable_plugin":
                required.add("plugin_id")
            if payload.keys() != required:
                raise ToolException("安装需提供原制品 digest，启用还需指定 plugin_id")
        elif payload.keys() & {"query", "digest", "plugin_id"}:
            raise ToolException("此操作不接受插件参数")
        elif request.action == "set":
            value = request.value
            match request.setting:
                case "theme":
                    valid = isinstance(value, str) and 0 < len(value) <= 160
                case "font_size":
                    valid = type(value) is int and 6 <= value <= 100
                case "word_wrap":
                    valid = value in ("on", "off", "bounded", "wordWrapColumn")
                case "notifications" | "sound":
                    valid = isinstance(value, bool)
                case _:
                    valid = False
            if not valid:
                raise ToolException("请指定一个支持的客户端设置和合法值")
        elif request.setting is not None or request.value is not None:
            raise ToolException("仅 set 接受 setting 和 value")
        if context.settings_session is None or not context.invocation_context.thread_binding:
            raise ToolException("需要从工作台当前对话发起")
        service = context.settings_session.service
        with service.use_snapshot(service.get_active_snapshot()):
            policy = service.get_tool_policy_resolver(context.agent_id)
            metadata = metadata_for_custom_tool(parse_custom_tool_spec({"tool_id": "workbench_settings"}))
            if ("workbench_settings" not in service.resolve_agent_tool_policy(context.agent_id).enabled_extension_names
                    or not policy.resolve(metadata).execution_enabled):
                raise ToolException("当前 Agent 已无权操作客户端设置")
        return await request_client_action("workbench_settings", payload)

    return StructuredTool.from_function(
        coroutine=invoke, name="workbench_settings", args_schema=WorkbenchSettings, handle_tool_error=True,
        description="发起窗口的主题、编辑器字号与换行、通知与声音。检查、准备客户端更新或查询进度，不能重启。"
                    "查找插件和 Skill、按摘要安装发行包、单独启用工作区声明式 Skill。"
                    "Workbench theme, editor, notifications, updates, plugin and Skill installation. 变更与联网需本人在原窗口确认。",
    )
