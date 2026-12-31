"""工具的可选展示声明；不参与策略身份或模型参数。"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

ActivityText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


ActivityCategory = Literal["read", "write", "edit", "glob", "grep", "command", "program", "discovery", "browser", "navigate", "screenshot", "settings", "tool"]


class ToolActivityUi(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    category: ActivityCategory | None = None
    target_field: Literal["path", "file_path", "pattern", "query", "cmd", "url"] | None = None
    target: str | None = Field(default=None, max_length=512)
    running: dict[str, ActivityText] = Field(default_factory=dict)


class ProgramCategory(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    category: ActivityCategory
    count: int = Field(ge=1, le=100)
    first: int = Field(ge=0, le=100)


class ProgramSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    states: dict[Literal["succeeded", "failed", "partial", "unknown", "cancelled", "not_started", "running"], Annotated[int, Field(ge=1, le=100)]]
    categories: list[ProgramCategory] = Field(max_length=13)


class TerminalAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    resource_id: str = Field(pattern=r"^term_[a-zA-Z0-9_-]+$")
    single_command: bool


class DownloadAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    gateway_id: ActivityText
    workspace_id: ActivityText
    path: str = Field(min_length=1)
    name: str = Field(min_length=1)


class McpRegistrationAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    gateway_id: ActivityText
    workspace_id: ActivityText
    server_id: ActivityText
    registration_id: ActivityText
    display_name: str
    persistent: bool


class _UiEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    presentation: Literal["terminal", "raw", "program"] | None = None
    activity: ToolActivityUi | None = None
    program: ProgramSummary | None = None
    terminal: TerminalAction | None = None
    download: DownloadAction | None = None
    mcp: McpRegistrationAction | None = None


class ToolUi(_UiEnvelope):
    """目录和插件声明不能提供实际调用才有的值。"""

    @model_validator(mode="after")
    def declaration_only(self) -> ToolUi:
        if self.terminal or self.mcp or self.download:
            raise ValueError("工具声明不能提供资源操作")
        if self.program is not None or self.activity and self.activity.target is not None:
            raise ValueError("工具声明不能指定调用目标或编排结果")
        return self


class ToolCallUi(_UiEnvelope):
    """只有实际调用可以产生资源操作，声明侧不能指定。"""

    @model_validator(mode="after")
    def projection_only(self) -> ToolCallUi:
        if self.activity and self.activity.target_field is not None:
            raise ValueError("工具调用不能包含目标取材字段")
        return self


class PluginServiceUi(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    tools: dict[str, ToolUi] = Field(default_factory=dict)


class ActivityTiming(BaseModel):
    """原生命周期派生的显示样本，不是新的执行账本。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    elapsed_ms: int = Field(ge=0)
