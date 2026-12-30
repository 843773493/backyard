"""只向用户原先发起消息的窗口请求具名偏好和安装更新。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from app.services.infrastructure.client_actions import request_client_action

if TYPE_CHECKING:
    from app.agents.custom_tools import CustomToolFactoryContext


class WorkbenchSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["read", "set", "update_status", "check_update", "prepare_update"]
    setting: Literal["theme", "font_size", "word_wrap", "notifications", "question_notifications", "sound"] | None = None
    value: StrictBool | StrictInt | str | None = Field(default=None)


def create_workbench_settings_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def invoke(**args: object) -> dict:
        request = WorkbenchSettings.model_validate(args)
        payload = request.model_dump(exclude_none=True)
        if request.action == "set":
            value = request.value
            match request.setting:
                case "theme":
                    valid = isinstance(value, str) and 0 < len(value) <= 160
                case "font_size":
                    valid = type(value) is int and 6 <= value <= 100
                case "word_wrap":
                    valid = value in ("on", "off", "bounded", "wordWrapColumn")
                case "notifications" | "question_notifications" | "sound":
                    valid = isinstance(value, bool)
                case _:
                    valid = False
            if not valid:
                raise ToolException("请指定一个支持的客户端设置和合法值")
        elif request.setting is not None or request.value is not None:
            raise ToolException("仅 set 接受 setting 和 value")
        if context.settings_session is None or not context.invocation_context.thread_binding:
            raise ToolException("需要从工作台当前对话发起")
        with context.settings_session.permissions() as allowed:
            if not allowed("workbench_settings"):
                raise ToolException("当前 Agent 已无权操作客户端设置")
        return await request_client_action("workbench_settings", payload)

    return StructuredTool.from_function(
        coroutine=invoke, name="workbench_settings", args_schema=WorkbenchSettings, handle_tool_error=True,
        description="发起窗口的主题、编辑器字号与换行、新回复通知 notifications、Agent 留言通知 question_notifications 和共用声音 sound。检查、准备客户端更新或查询进度，不能重启。"
                    "Workbench theme, editor, notifications, sound and client updates. 按原授权执行并读回机器结果。系统许可、登录或额外授权由本人另行办理，结果未知时不得重复提交。",
    )
