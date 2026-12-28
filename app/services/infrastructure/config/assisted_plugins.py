"""只向对话开放当前工作区绑定中显式声明的有限标量设置。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field

from app.core.config_sources import config_revision
from app.schemas.internal_v2.config import ConfigSourceDocumentDTO, ConfigSourceValues
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.config.workspace_plugins import (
    gateway_workspace_bindings,
)

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService


class PluginChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)
    identity: str = Field(min_length=1, max_length=160)
    field: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
    value: bool | int | float


@dataclass(frozen=True)
class PluginFields:
    path: tuple[str, ...]
    fields: dict[str, dict]
    digest: str

    def writable(self, key: str) -> bool:
        return self.fields[key]["x-backyard-agent"] == "read-write" and not self.fields[key].get("readOnly")

    def check(self, key: str, value: object) -> None:
        if key not in self.fields or not Draft202012Validator(self.fields[key]).is_valid(value):
            raise ValueError("插件字段未授权或参数不符合声明")


def _fields(schema: dict) -> dict[str, dict]:
    # 只接受封闭对象的直接属性，组合条件、引用、任意文本与自由键值交给原设置页。
    if (schema.get("type") != "object" or schema.get("additionalProperties") is not False
            or schema.get("writeOnly") or not isinstance(schema.get("properties"), dict)
            or schema.keys() - {"type", "properties", "additionalProperties", "required", "title", "description", "$schema"}):
        return {}
    return {
        key: field for key, field in schema["properties"].items()
        if isinstance(field, dict) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", key)
        and key.casefold() not in {"command", "args", "cwd", "env", "headers"}
        and field.get("x-backyard-agent") in ("read", "read-write")
        and field.get("type") in ("boolean", "integer", "number")
        and not field.get("writeOnly")
        and not field.keys() - {"type", "x-backyard-agent", "title", "description", "readOnly", "writeOnly",
                                "default", "enum", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"}
    }


async def plugin_fields(service: ConfigService, document: ConfigSourceValues,
                        identity: str | None = None) -> dict[str, PluginFields]:
    active, _ = service.get_workspace_plugin_binding_snapshot()
    bindings = [binding for binding in gateway_workspace_bindings(active)
                if binding.enabled and binding.workspace_id == document.workspace_id
                and (identity is None or identity == f"{binding.package_id}/{binding.package_version}/{binding.plugin_id}")]
    if not bindings:
        return {}
    declarations = await service.get_workspace_plugin_schemas(bindings, gateway_id=document.gateway_id)
    if service.get_active_snapshot().revision != document.active_digest:
        raise ConfigConflictError("查询插件声明期间活动配置已变化")
    result = {}
    for declaration in declarations.plugins:
        binding = declaration.binding
        schema = declaration.configuration_schema
        if schema and (fields := _fields(schema)):
            key = f"{binding.package_id}/{binding.package_version}/{binding.plugin_id}"
            path = ("plugins", "configuration", "values", binding.package_id, binding.plugin_id)
            result[key] = PluginFields(path, fields, config_revision(schema))
    return result


async def plugin_edit_contract(service: ConfigService, document: ConfigSourceDocumentDTO, change: PluginChange) -> PluginFields:
    plugin = (await plugin_fields(service, document, change.identity)).get(change.identity)
    if plugin is None or change.field not in plugin.fields or not plugin.writable(change.field):
        raise ConfigConflictError("没有当前版本的可写插件字段，请重新搜索")
    plugin.check(change.field, change.value)
    return plugin
