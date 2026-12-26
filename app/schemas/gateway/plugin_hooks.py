"""Workspace 插件生命周期事件的公开字段与声明。"""

from typing import Annotated, Literal, Self

from backyard_plugin_sdk.commands import PluginServiceContribution
from pydantic import BaseModel, ConfigDict, Field, model_validator

HookEvent = Literal[
    "thread.created", "input.accepted", "tool.before", "tool.finished",
    "turn.finished", "interrupt.accepted", "compaction.started", "compaction.finished",
]
HookId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]


class PluginHookContribution(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    version: Literal[1]
    id: HookId
    event: HookEvent
    service_id: HookId
    purpose: str = Field(min_length=1, max_length=256, pattern=r"\S")
    tool_ids: list[HookId] = Field(default_factory=list, max_length=128)

    @model_validator(mode="after")
    def validate_tools(self) -> Self:
        if self.event == "tool.before" and not self.tool_ids:
            raise ValueError("工具前检查必须声明精确工具 ID")
        if self.tool_ids and self.event not in ("tool.before", "tool.finished"):
            raise ValueError("仅工具事件可指定工具 ID")
        if len(set(self.tool_ids)) != len(self.tool_ids):
            raise ValueError("工具 ID 不得重复")
        return self


def validate_plugin_hooks(
    hooks: list[PluginHookContribution], services: list[PluginServiceContribution], instance_scope: str,
) -> None:
    if hooks and instance_scope != "workspace":
        raise ValueError("Hook 仅可由 Workspace 插件声明")
    handlers = {s.service_id for s in services if s.service_type == "hook" and s.protocol == "http"}
    if any(hook.service_id not in handlers for hook in hooks):
        raise ValueError("Hook 必须引用本插件的 hook/http 受管服务")


class PluginHookReply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    decision: Literal["continue", "deny"]
    reason: str | None = Field(default=None, min_length=1, max_length=256, pattern=r"\S")

    @model_validator(mode="after")
    def validate_decision(self) -> Self:
        if (self.decision == "deny") != (self.reason is not None):
            raise ValueError("只有拒绝工具时必须填写原因")
        return self


class PluginHookAuthorization(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    package_id: HookId
    package_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    package_version: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.+_-]*$")
    plugin_id: HookId
    hook: PluginHookContribution
    state: Literal["enabled", "disabled", "revoked"]

    @property
    def key(self) -> tuple[str, str, str, str]:
        return self.package_id, self.plugin_id, self.package_version, self.hook.id


class PluginHookAuthorizations(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    items: list[PluginHookAuthorization]
