"""templates v1 只接受可移植的业务输入。目标身份和授权均由目标重新选择。"""

import re
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    model_validator,
)

_Id = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$")]
_PRIVATE = re.compile(
    r"(?i)(?:secret:|env:|file:|backyard:|\$\{|(?:^|[\s(='\"])(?:[a-z]:[\\/]|\\\\|~/|/|\.\./)"
    r"|bearer\s+|sk-[a-z0-9_-]{10,}|-----BEGIN .*PRIVATE KEY|(?:password|token|api[_-]?key)\s*[:=])"
)


def _public_text(value: str) -> str:
    if not value.strip() or _PRIVATE.search(value):
        raise ValueError("模板文字不能为空或包含私有路径、秘密及凭据引用")
    return value


_Text = Annotated[str, Field(max_length=4096), AfterValidator(_public_text)]


class _Fields(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class _Agent(_Fields):
    system_prompt: _Text
    description: _Text = Field(default="", max_length=512)


class _ModelPlan(_Fields):
    fallback_count: int = Field(default=0, ge=0, le=8)


class _SkillSet(_Fields):
    bundled_groups: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{1,63}$")]] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def unique_groups(self) -> Self:
        if len(set(self.bundled_groups)) != len(self.bundled_groups):
            raise ValueError("bundled_groups 包含重复组")
        return self


class _Configuration(_Fields):
    auto_summarize: bool


class _Task(_Fields):
    content: _Text
    daily_at: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    timezone: str = Field(max_length=64)
    delivery_mode: Literal["queue", "start_or_steer_turn", "mailbox", "context_only"]

    @model_validator(mode="after")
    def known_timezone(self) -> Self:
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("timezone 需要有效的 IANA 时区") from exc
        return self


class _Mcp(_Fields):
    transport: Literal["streamable_http"]
    authorization: _Text = Field(max_length=256)


class _Channel(_Fields):
    platform: _Id
    authorization: _Text = Field(max_length=256)


_FIELDS = {
    "agent": _Agent, "model_plan": _ModelPlan, "skill_set": _SkillSet, "configuration": _Configuration,
    "persistent_task": _Task, "mcp": _Mcp, "channel": _Channel,
}


class PluginTemplateContribution(_Fields):
    id: _Id
    kind: str
    format_version: int
    name: _Text = Field(max_length=200)
    values: dict[str, JsonValue]
    depends_on: list[_Id] = Field(default_factory=list, max_length=32)
    shareable: bool = False

    @model_validator(mode="after")
    def validate_domain(self) -> Self:
        if self.format_version != 1 or self.kind not in _FIELDS:
            raise ValueError(f"模板 {self.id} 不支持该 kind 或 format_version")
        if len(set(self.depends_on)) != len(self.depends_on):
            raise ValueError(f"模板 {self.id} 的 depends_on 重复")
        try:
            _FIELDS[self.kind].model_validate(self.values)
        except ValidationError as exc:
            raise ValueError(f"模板 {self.id} 的 values 无效：{exc}") from exc
        return self


def validate_plugin_templates(templates: list[PluginTemplateContribution]) -> None:
    if len(templates) > 32 or sum(len(item.model_dump_json().encode()) for item in templates) > 65536:
        raise ValueError("每个插件最多声明 32 项模板，合计不超过 64 KiB")
    graph = {item.id: item.depends_on for item in templates}
    for key, refs in graph.items():
        missing = set(refs).difference(graph)
        if missing:
            raise ValueError(f"模板 {key} 的 depends_on 找不到同插件模板 {sorted(missing)}")
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise ValueError(f"模板 depends_on 循环引用：{exc.args[1]}") from exc
