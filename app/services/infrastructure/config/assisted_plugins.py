"""插件具名管理操作、运行身份证据及同版本清单声明的设置。"""

from __future__ import annotations

from asyncio import to_thread
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from jsonpointer import resolve_pointer
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from app.core.config_sources import config_revision
from app.schemas.gateway.config import GatewayConfigSourceDocumentDTO
from app.schemas.gateway.plugin_installation import (
    InstallPluginRequest,
    PluginInventoryResultDTO,
    PluginShareSelection,
    PluginSourceArtifact,
)
from app.schemas.gateway.service_plugin import (
    PluginConfigurationSchemaDTO,
    PluginSlotStatusDTO,
    PluginUninstallRequest,
)
from app.schemas.internal_v2.config import ConfigSourceDocumentDTO, ConfigSourceValues
from app.services.infrastructure.config.setting_fields import (
    REMOVE,
    declared_fields,
    parts,
    public_value,
    validate_edit,
)
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.config.workspace_plugins import (
    gateway_workspace_bindings,
)
from configs.inheritance.values import json_pointer
from configs.plugin_versions import BUNDLED_PLUGIN_VERSION, is_workspace_host_plugin

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService


class PluginChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)
    identity: str = Field(min_length=1, max_length=160)
    field: str = Field(min_length=1, max_length=512)
    value: JsonValue


class PluginAction(BaseModel):
    """单个插件管理动作；目标和业务证据会随预览冻结。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)
    action: Literal["set_parameter", "enable", "disable", "install", "uninstall", "restart"]
    identity: str = Field(min_length=1, max_length=256)
    gateway_id: str | None = Field(default=None, min_length=1, max_length=160)
    gateway_connection_id: str | None = Field(default=None, min_length=1, max_length=160)
    workspace_id: str | None = Field(default=None, min_length=1, max_length=160)
    scope: Literal["workspace", "gateway", "template"] = "workspace"
    source_key: str | None = Field(default=None, min_length=1, max_length=160)
    field: str | None = Field(default=None, min_length=1, max_length=512)
    value: JsonValue = None
    installation_id: str | None = Field(default=None, min_length=1, max_length=160)
    revision: str | None = Field(default=None, min_length=1, max_length=160)
    expected_instance_id: str | None = Field(default=None, min_length=1, max_length=160)
    expected_attempt_id: str | None = Field(default=None, min_length=1, max_length=160)
    workspace_config_revision: str | None = Field(default=None, min_length=1, max_length=160)
    path: str | None = Field(default=None, min_length=1, max_length=2048)
    development_directory: bool = False
    expected_digest: str | None = None
    source_id: str | None = None
    source_query: str = ""
    source_cursor: str | None = None
    artifact: PluginSourceArtifact | None = None
    catalog_revision: str | None = None
    runtime_digest: str | None = None
    source_base_url: str | None = None
    shared: PluginShareSelection | None = None

    @model_validator(mode="after")
    def action_fields(self) -> PluginAction:
        if self.action == "restart" and (self.scope == "template" or (self.scope == "workspace") != (self.workspace_id is not None)):
            raise ValueError("重启必须指向对应的 Gateway 或明确的工作区实例")
        if self.action == "set_parameter" and self.scope == "template":
            raise ValueError("插件参数不能写入新建工作区模板")
        if self.action == "set_parameter":
            if self.field is None or "value" not in self.model_fields_set:
                raise ValueError("set_parameter 需要 field 和 value")
        elif self.field is not None or self.value is not None:
            raise ValueError("仅 set_parameter 可以接收 field 和 value")
        if self.action == "uninstall" and self.installation_id is None:
            raise ValueError("uninstall 需要 inventory 返回的 installation_id")
        if self.action == "restart" and (self.revision is None or (self.expected_instance_id is None) == (self.expected_attempt_id is None)):
            raise ValueError("restart 需要 revision 及唯一的实例或启动尝试身份")
        if self.action != "restart" and any((self.revision, self.expected_instance_id, self.expected_attempt_id, self.workspace_config_revision)):
            raise ValueError("只有 restart 可以接收实例证据")
        if self.action != "uninstall" and self.installation_id is not None:
            raise ValueError("只有 uninstall 可以接收 installation_id")
        if self.action != "install" and any((
            self.path, self.development_directory, self.expected_digest, self.source_id, self.source_query,
            self.source_cursor, self.artifact, self.catalog_revision, self.runtime_digest, self.source_base_url, self.shared,
        )):
            raise ValueError("只有 install 可以接收安装来源")
        return self


@dataclass(frozen=True)
class PluginActionPreview:
    action: PluginAction
    gateway_id: str
    operation_id: str
    details: dict

    def install_request(self) -> InstallPluginRequest:
        action = self.action
        return InstallPluginRequest(
            gateway_id=self.gateway_id, gateway_connection_id=action.gateway_connection_id,
            operation_id=self.operation_id, path=action.path or "", development_directory=action.development_directory,
            expected_digest=action.expected_digest, source_id=action.source_id, artifact=action.artifact,
            catalog_revision=action.catalog_revision, source_base_url=action.source_base_url,
            source_query=action.source_query, source_cursor=action.source_cursor,
            runtime_digest=action.runtime_digest, shared=action.shared,
        )

    def uninstall_request(self) -> PluginUninstallRequest:
        package_id, version, _ = self.action.identity.split("/")
        return PluginUninstallRequest(gateway_id=self.gateway_id, gateway_connection_id=self.action.gateway_connection_id,
            package_id=package_id, package_version=version, operation_id=self.operation_id,
            installation_id=self.action.installation_id)


def restart_evidence(slot: PluginSlotStatusDTO) -> dict[str, str] | None:
    """查询和预览共用原实例证据。进程内团队只支持恢复失败的启动或停止。"""
    if slot.declarative:
        return None
    if is_workspace_host_plugin(slot.binding.package_id, slot.binding.plugin_id):
        if slot.state == "failed" and slot.workspace_attempt_id and slot.workspace_config_revision:
            return {"expected_attempt_id": slot.workspace_attempt_id,
                    "workspace_config_revision": slot.workspace_config_revision}
    elif slot.binding.enabled:
        if slot.state == "ready" and slot.instance:
            return {"expected_instance_id": slot.instance.instance_id}
        if slot.state == "failed" and slot.attempt_id:
            return {"expected_attempt_id": slot.attempt_id}
    return None


def edit_plugin_binding(
    action: PluginAction, entries: list[dict], effective: list[dict], bundled_state: str | None,
) -> list[dict]:
    """一条绑定由包和插件确定。只有选中项换版时才修改原版本选择。"""
    package, version, plugin = action.identity.split("/")

    def selected(entry: dict) -> bool:
        return (entry["package_id"], entry["plugin_id"]) == (package, plugin)

    current = [entry for entry in effective if selected(entry)]
    positions = [i for i, entry in enumerate(entries) if selected(entry)]
    if len(current) > 1 or len(positions) > 1:
        raise ValueError("目标来源包含重复插件绑定")
    same_version = bool(current and current[0]["package_version"] == version)
    enable = action.action == "enable"
    if not enable and not same_version:
        raise ValueError("目标范围没有可停用的精确插件绑定")
    if same_version and current[0].get("enabled", True) is enable:
        raise ValueError("插件已经处于所请求状态")
    if positions and same_version:
        edited = {**entries[positions[0]], "enabled": enable}
    else:
        follow = bundled_state == "current" or is_workspace_host_plugin(package, plugin)
        edited = {"package_id": package, "plugin_id": plugin, "enabled": enable,
                  "package_version": BUNDLED_PLUGIN_VERSION if follow else version}
        if bundled_state == "historical":
            edited["pinned"] = True
    updated = list(entries)
    if positions:
        updated[positions[0]] = edited
    else:
        updated.append(edited)
    return updated


@dataclass(frozen=True)
class PluginFields:
    path: tuple[str, ...]
    fields: dict[str, dict]
    digest: str
    schema: dict

    def writable(self, key: str) -> bool:
        return not self.fields[key].get("readOnly")

    def check(self, key: str, value: object) -> None:
        if key not in self.fields or not Draft202012Validator(self.fields[key]).is_valid(value):
            raise ValueError("插件字段未授权或参数不符合声明")


def describe_plugin_fields(fields: dict[str, dict], *, writable: bool) -> dict:
    return {key: {"type": spec["type"], "writable": writable and not spec.get("readOnly"),
                  **({"reason": "user_action_required", "entry": "目标 Gateway 的插件设置"} if spec.get("x-backyard-user-action") else {}),
                  **{name: spec[name] for name in ("title", "description", "enum", "minimum", "maximum",
                                                    "exclusiveMinimum", "exclusiveMaximum", "multipleOf") if name in spec}}
            for key, spec in fields.items()}


def plugin_values(values: dict, fields: dict) -> dict:
    return {key: public_value(parts("/" + key), value, schema=fields[key], node=fields[key]) for key in fields
            if (value := resolve_pointer(values, "/" + key, REMOVE)) is not REMOVE}


def installed_plugin_settings(
    declaration: PluginConfigurationSchemaDTO, document: ConfigSourceValues | GatewayConfigSourceDocumentDTO,
    *, writable: bool, field: str | None = None,
) -> dict:
    """参数路径不含版本，运行层和保存层必须各自核对绑定和字段可见性。"""
    package, version, plugin = declaration.package_id, declaration.package_version, declaration.plugin_id

    def values(layer: dict) -> dict | None:
        plugins = layer.get("plugins", {})
        if any((entry["package_id"], entry["package_version"], entry["plugin_id"]) == (package, version, plugin)
               for entry in plugins.get("runtime", {}).get("entries", [])):
            return plugins.get("configuration", {}).get("values", {}).get(package, {}).get(plugin, {})
        return None

    current = values(document.effective)
    saved = values(document.source_effective)
    schema = declaration.configuration_schema
    fields = declared_fields(schema, current or {})
    if field is not None:
        if field not in fields:
            raise ConfigConflictError("插件字段不可用，请重新查找")
        fields = {field: fields[field]}
    saved_fields = fields if saved == current else {
        key: spec for key, spec in declared_fields(schema, saved or {}).items() if key in fields
    }
    return {
        "bound": current is not None,
        "fields": describe_plugin_fields(fields, writable=current is not None and writable and document.writable),
        "effective": plugin_values(current or {}, fields),
        "saved": plugin_values(saved or {}, saved_fields),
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
        path = ("plugins", "configuration", "values", binding.package_id, binding.plugin_id)
        current = resolve_pointer(document.effective, json_pointer(path), {})
        if schema and (fields := declared_fields(schema, current)):
            key = f"{binding.package_id}/{binding.package_version}/{binding.plugin_id}"
            result[key] = PluginFields(path, fields, config_revision(schema), schema)
    return result


def validate_plugin_edit(schema: dict, path: tuple[str, ...], document, field: str, value: object) -> None:
    layers = tuple(resolve_pointer(layer, json_pointer(path), {}) for layer in (
        document.source_effective, document.source_inherited, document.effective,
    ))
    validate_edit(schema, parts("/" + field), value, plugin=True, layers=layers)


async def plugin_edit_contract(service: ConfigService, document: ConfigSourceDocumentDTO, change: PluginChange) -> PluginFields:
    plugin = (await plugin_fields(service, document, change.identity)).get(change.identity)
    if plugin is None or change.field not in plugin.fields or not plugin.writable(change.field):
        raise ConfigConflictError("没有当前版本的可写插件字段，请重新搜索")
    validate_plugin_edit(plugin.schema, plugin.path, document, change.field, change.value)
    plugin.check(change.field, change.value)
    return plugin


async def verify_plugin_install_source(
    action: PluginAction, current_gateway_id: str, inventory: PluginInventoryResultDTO,
) -> PluginAction:
    """只读核实安装来源与所选插件身份，并冻结本地制品摘要。"""
    if action.action != "install":
        raise ValueError("安装来源校验只接受 install 动作")
    package_id, package_version, plugin_id = action.identity.split("/", maxsplit=2)
    target_gateway_id = action.gateway_id or current_gateway_id
    selections = sum((bool(action.path), action.source_id is not None, action.runtime_digest is not None,
                      action.shared is not None))
    if selections != 1:
        raise ValueError("安装必须且只能指定一种来源")

    if action.path:
        if target_gateway_id != current_gateway_id or action.gateway_connection_id is not None:
            raise ValueError("远端插件安装不能使用当前机器的本机路径")
        path = Path(action.path)
        if not path.is_absolute():
            raise ValueError("本机插件安装路径必须是绝对路径")
        from app.gateway.plugins.packages import PluginPackageStore

        if action.development_directory:
            manifest, digest = await to_thread(PluginPackageStore.inspect_directory, path)
            if action.expected_digest is not None and action.expected_digest.lower().removeprefix("sha256:") != digest:
                raise ValueError("开发插件目录摘要与请求不匹配")
        else:
            manifest, digest = await to_thread(PluginPackageStore.inspect_zip, path, action.expected_digest)
        if (manifest.package_id, manifest.version) != (package_id, package_version):
            raise ValueError("安装制品的包名或版本与插件 identity 不匹配")
        if plugin_id not in {item.id for item in manifest.plugins}:
            raise ValueError("安装制品未声明 identity 指定的插件")
        return action.model_copy(update={"expected_digest": f"sha256:{digest}"})

    if action.source_id is not None:
        artifact = action.artifact
        if artifact is None or (artifact.package_id, artifact.package_version) != (package_id, package_version):
            raise ValueError("来源制品与插件 identity 不匹配")
        if action.expected_digest is not None or action.runtime_digest is not None or action.shared is not None:
            raise ValueError("来源安装混入了其它制品来源")
        return action

    if action.runtime_digest is not None:
        artifact = next((item for item in inventory.runtime_catalog.items
                         if item.digest == action.runtime_digest), None)
        if artifact is None:
            raise ValueError("随附制品不属于目标 Gateway 当前发行清单")
        manifest = artifact.manifest
        if (manifest.package_id, manifest.version) != (package_id, package_version):
            raise ValueError("随附制品与插件 identity 不匹配")
        if plugin_id not in {item.id for item in manifest.plugins}:
            raise ValueError("随附制品未声明 identity 指定的插件")
        return action

    shared = action.shared
    if shared is None or target_gateway_id != current_gateway_id or action.gateway_connection_id is not None:
        raise ValueError("共享制品必须由目标 Gateway 直接选择来源连接")
    if shared.gateway_id == target_gateway_id or not shared.gateway_connection_id:
        raise ValueError("共享制品必须来自另一 Gateway 的明确连接")
    item = shared.item
    if ((item.package_id, item.package_version) != (package_id, package_version)
            or (item.plugin_id is not None and item.plugin_id != plugin_id)
            or item.template_id is not None):
        raise ValueError("共享制品与插件 identity 不匹配")
    return action
