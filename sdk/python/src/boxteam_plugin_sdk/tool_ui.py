"""工具的可选展示声明；不参与策略身份或模型参数。"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

ActivityText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ToolActivityUi(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    running: dict[str, ActivityText] = Field(default_factory=dict)


class ToolUi(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    activity: ToolActivityUi | None = None


class PluginServiceUi(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    tools: dict[str, ToolUi] = Field(default_factory=dict)


class ActivityTiming(BaseModel):
    """原生命周期派生的显示样本，不是新的执行账本。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    elapsed_ms: int = Field(ge=0)
