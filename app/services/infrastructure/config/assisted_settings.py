"""对话仅可操作已声明的工作区设置。来源正文和凭据不进入工具结果。"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING, Literal

from jsonpointer import resolve_pointer
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.config_sources import config_revision
from app.schemas.gateway.config import GatewayConfigSourceDocumentDTO
from app.schemas.internal_v2.config import (
    ConfigSourceDocumentDTO,
    ConfigSourceEditRequest,
    ConfigSourceValues,
)
from app.services.infrastructure.config.assisted_models import (
    ModelAction,
    ModelActionPreview,
    preview_model_action,
    profile_consumers,
    profile_overridden,
)
from app.services.infrastructure.config.assisted_plugins import (
    PluginAction,
    PluginChange,
    PluginFields,
    describe_plugin_fields,
    plugin_edit_contract,
    plugin_values,
)
from app.services.infrastructure.config.assisted_settings_receipts import SettingsTarget
from app.services.infrastructure.config.derived_tasks import DERIVED_TASKS
from app.services.infrastructure.config.llm_catalog import public_endpoint
from app.services.infrastructure.config.llm_resolution import LlmResolution
from app.services.infrastructure.config.setting_fields import (
    REMOVE,
    edit_hints,
    field_root,
    field_schema,
    parts,
    public_value,
    source_path,
    source_scope,
    source_values,
    validate_edit,
)
from app.services.infrastructure.config.source_document import (
    parse_source_text,
    redact_source_payload,
    remove_source_value,
    set_source_value,
)
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.config.workspace_plugins import (
    workspace_plugin_entries,
)
from app.services.infrastructure.mcp.registrations import AgentServerDefinition
from configs.inheritance.values import json_pointer

if TYPE_CHECKING:
    from app.services.infrastructure.config.snapshot import ConfigSnapshot
    from app.services.infrastructure.config_service import ConfigService

WORKSPACE_SOURCE = "workspace_root_mutable_override"
Domain = Literal["field", "provider", "model", "model_plan", "agent", "task", "plugin"]


class PersistentServerDefinition(AgentServerDefinition):
    enabled: bool = Field(description="持久定义是否在工作区启动时自动连接")


class McpAction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    action: Literal["register", "edit", "retain", "remove", "enable", "disable"]
    server_id: str | None = None
    registration_id: str | None = Field(default=None, description="操作已有服务须提供从当前工作区读到的注册身份")
    definition: PersistentServerDefinition | None = None


class DefinitionImport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    source: SettingsTarget
    source_revision: str = Field(min_length=1, max_length=128)
    items: list[str] = Field(min_length=1, max_length=64, description="从 definitions 目录选取的完整 ID，含所需依赖")
    destination: SettingsTarget

    @model_validator(mode="after")
    def validate_sources(self) -> DefinitionImport:
        if any(t.scope != "workspace" or not t.workspace_id or not t.source_key for t in (self.source, self.destination)):
            raise ValueError("导入需要明确指定两个工作区及其配置来源")
        if (self.source.gateway_id, self.source.workspace_id, self.source.source_key) == (
                self.destination.gateway_id, self.destination.workspace_id, self.destination.source_key):
            raise ValueError("请选择不同的导入来源和目标")
        return self


class SettingsChange(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)
    fields: dict[str, object] = Field(default_factory=dict, max_length=1024,
        description="使用查询返回的叶字段 JSON Pointer。已有对象按 children 分项修改，数组整体编辑，显式 null 表示设置为空。")
    remove: list[str] = Field(default_factory=list, max_length=1024, description="移除指定字段的本层覆盖以恢复继承。")
    target: SettingsTarget | None = None
    client_ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$", description="工作台偏好用已发现的窗口引用，每次只改一个字段。")
    plugin: PluginChange | None = None
    plugin_action: PluginAction | None = None
    model_action: ModelAction | None = None
    mcp_action: McpAction | None = None
    definition_import: DefinitionImport | None = None
    draft_action: Literal["stage", "replace", "undo", "discard", "finalize"] | None = None
    draft_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    draft_revision: int | None = Field(default=None, ge=1)
    draft_change: dict | None = None
    field_path: str | None = Field(default=None, min_length=1, max_length=512)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)

    @model_validator(mode="after")
    def validate_operation(self) -> SettingsChange:
        if self.client_ref is not None and (self.target or self.draft_action or len(self.fields) + len(self.remove) != 1):
            raise ValueError("客户端偏好需单独指定窗口和一个字段")
        if self.draft_action is not None:
            if any((self.plugin, self.plugin_action, self.model_action, self.mcp_action, self.definition_import, self.fields, self.remove)):
                raise ValueError("草稿动作不能与直接设置变更混用")
            if self.draft_action in {"stage", "replace"} and self.draft_change is None:
                raise ValueError("暂存草稿需要 draft_change")
            if self.draft_action not in {"stage", "replace"} and self.draft_change is not None:
                raise ValueError("该草稿动作不接受 draft_change")
            if self.draft_action == "undo" and self.field_path is None:
                raise ValueError("撤销草稿字段需要 field_path")
            if self.draft_action != "undo" and self.field_path is not None:
                raise ValueError("field_path 仅用于撤销草稿字段")
            if self.draft_action == "stage" and ((self.draft_id is None) != (self.draft_revision is None)):
                raise ValueError("追加草稿需要同时提供 draft_id 和 draft_revision")
            if self.draft_action != "stage" and (self.draft_id is None or self.draft_revision is None):
                raise ValueError("草稿操作需要确切 draft_id 和 draft_revision")
            return self
        definitions = bool(self.fields or self.remove)
        if not definitions and self.target:
            raise ValueError("具名操作应使用该操作自身的目标")
        if self.draft_id or self.draft_revision or self.draft_change is not None or self.field_path:
            raise ValueError("草稿参数需要指定 draft_action")
        pointers = [*self.fields, *self.remove]
        ordered = sorted(parts(pointer) for pointer in pointers)
        if any(b[:len(a)] == a for a, b in pairwise(ordered)):
            raise ValueError("同一批不能重复编辑字段或同时替换其父对象")
        if sum((self.plugin is not None, self.plugin_action is not None, self.model_action is not None, self.mcp_action is not None,
                self.definition_import is not None, definitions)) != 1:
            raise ValueError("请单独提交一项具名操作或一批字段变更")
        return self


def _fields(values: Mapping, path: tuple[str, ...], keys: tuple[str, ...]) -> dict:
    for part in path:
        values = values.get(part, {})
    return {key: values[key] for key in keys if key in values}


def _objects(values: Mapping, domain: Domain | None, plugins: dict[str, PluginFields]) -> Iterator[tuple[str, str, tuple[str, ...], tuple[str, ...] | dict[str, dict]]]:
    llm = values["llm"]
    if domain in (None, "agent"):
        for key in sorted(values["agents"]):
            yield "agent", key, ("agents", key), ("name", "model_plan_id")
    if domain in (None, "task"):
        for key, task in DERIVED_TASKS.items():
            yield "task", key, task.path, task.fields
    if domain in (None, "model_plan"):
        for key in sorted(llm["model_plans"]):
            yield "model_plan", key, ("llm", "model_plans", key), ("name", "primary", "fallbacks")
    if domain in (None, "provider", "model"):
        for key, provider in sorted(llm["providers"].items()):
            path = ("llm", "providers", key)
            if domain != "model":
                yield "provider", key, path, ("name",)
            if domain != "provider":
                for model in sorted(provider["models"]):
                    yield "model", f"{key}/{model}", (*path, "models", model), ("name", "model")
    for identity, plugin in sorted(plugins.items()):
        yield "plugin", identity, plugin.path, plugin.fields


def _public_values(values: Mapping, kind: str, path: tuple[str, ...], keys: tuple[str, ...] | dict[str, dict]) -> dict:
    if isinstance(keys, dict):
        return plugin_values(resolve_pointer(values, json_pointer(path), {}), keys)
    result = _fields(values, path, keys)
    if kind == "model_plan" and "primary" in result:
        # 方案成员可能包含请求覆盖，只交付稳定模型引用。
        result["primary"] = _fields(result["primary"], (), ("provider_id", "model_id"))
        result["fallbacks"] = [_fields(item, (), ("provider_id", "model_id")) for item in result.get("fallbacks", [])]
    return result


def query_settings(document: ConfigSourceValues | GatewayConfigSourceDocumentDTO, agent_id: str, *, domain: Domain | None,
                   schema: dict | None = None, scope: str = "workspace",
                   snapshot: ConfigSnapshot | None = None,
                   plugins: dict[str, PluginFields] | None = None, plugin_writable: bool = False,
                   identity: str | None = None, query: str = "", offset: int = 0, limit: int = 10) -> dict:
    values = document.effective
    if domain in (None, "field"):
        root = field_root(schema or document.json_schema, scope)
        local = source_values(parse_source_text(document.jsonc), scope) if hasattr(document, "jsonc") else {}
        if identity is None:
            raise ValueError("读取需要明确的字段路径")
        path = parts(identity)
        node = field_schema(root, path, values)
        if path[0] == "plugins" or path[:2] == ("mcp", "servers"):
            raise ValueError("请经对应插件或 MCP 管理入口查看")
        info = {key: node[key] for key in ("title", "description", "type", "enum", "minimum", "maximum",
                                           "minLength", "maxLength", "pattern", "readOnly") if key in node}
        if "default" in node and not isinstance(node["default"], (dict, list)):
            info["default"] = public_value(path, node["default"])
        item = {"id": identity, "domain": "field", "schema": info, "source_key": document.source_key,
                **edit_hints(root, path, writable=document.writable and not node.get("readOnly"))}
        for key, layer in (("effective", values), ("saved", document.source_effective),
                           ("inherited", document.source_inherited), ("local", local)):
            value = resolve_pointer(layer, identity, REMOVE)
            if value is not REMOVE:
                item[key] = public_value(path, value, schema=root, node=field_schema(root, path, layer))
        origins = document.origins if isinstance(document, GatewayConfigSourceDocumentDTO) else document.active_origins
        item["origins"] = [o.model_dump() for o in origins if o.path == identity]
        if path[:2] == ("tooling", "network") and isinstance(document, ConfigSourceValues):
            item["tool_network"] = document.tool_network
            item["origins"] = [o.model_dump() for o in origins if o.path.startswith("/tooling/network/")]
        if (path[0] == "profiles" and len(path) >= 4 and path[2] == "settings"
                and path[3] in {"network", "model_options"} and snapshot is not None):
            if snapshot.revision != document.active_digest:
                raise ConfigConflictError("读取配置节点期间版本已变化，请重新查询")
            pointer = json_pointer(path[:2])
            matches = [(target, ancestor) for target, _, ancestor in profile_consumers(snapshot, document.source_key)
                       if ancestor.location.pointer == pointer]
            item["used_by"] = [json_pointer(target) for target, _ in matches]
            if matches:
                profile = matches[0][1]
                for key, resolved in (("effective", profile), ("inherited", profile.parent)):
                    if resolved is None:
                        continue
                    value = resolve_pointer(resolved.settings, json_pointer(path[3:]), REMOVE)
                    if value is not REMOVE:
                        item[key] = public_value(path, redact_source_payload(value, path), schema=root, node=node)
                if "effective" in item:
                    origin = profile.origins.locate(path[3:])
                    item["origins"] = [{"path": identity, "source_key": snapshot.graph.source_keys[origin.source_uri],
                                        "definition_path": origin.pointer}]
        if len(json.dumps(item, ensure_ascii=False).encode()) > 32768:
            raise ValueError("对象超出读取预算，请选择子字段")
        page = {"items": [item], "next_offset": None}
        return {**page, "agent_id": agent_id, "gateway_id": document.gateway_id, "workspace_id": getattr(document, "workspace_id", None),
                "source_key": document.source_key, "scope": scope, "state": document.status.state,
                "restart_required": document.status.restart_required}
    items = []
    size = 0
    more = False
    matched = 0
    plugins = plugins or {}
    for kind, key, path, keys in _objects(values, domain, plugins):
        if identity is not None and key != identity:
            continue
        if kind == "task":
            path = ("agents", agent_id, "derived_tasks", *path)
        effective = _public_values(values, kind, path, keys)
        name = DERIVED_TASKS[key].label if kind == "task" else effective.get("name") or effective.get("model", "")
        if kind == "plugin":
            name = key
        label = {"provider": "服务商", "model": "模型", "model_plan": "模型方案", "agent": "智能体", "task": "派生任务", "plugin": "插件"}[kind]
        pointer = json_pointer(path)
        if query.casefold() not in f"{label} {kind} {key} {name} {tuple(keys) if kind == 'plugin' else pointer}".casefold():
            continue
        matched += 1
        if identity is None and matched <= offset:
            continue
        item = {"domain": kind, "id": key, "name": name, "fields": keys, "scope": "workspace",
                "writable_source": document.source_key if document.writable else None}
        if kind == "plugin":
            plugin = plugins[key]
            item["fields"] = describe_plugin_fields(plugin.fields, writable=plugin_writable and document.writable)
            if not any(field["writable"] for field in item["fields"].values()):
                item["writable_source"] = None
        else:
            item["path"] = pointer
            if identity is not None or kind == "task":
                item["children"] = {field: json_pointer((*path, field)) for field in keys}
        if identity is not None:
            if kind == "task":
                effective.setdefault("enabled", False)
            prefix = pointer + "/"
            item.update(effective=effective, saved=_public_values(document.source_effective, kind, path, keys),
                        inherited=_public_values(document.source_inherited, kind, path, keys),
                        origins=[origin.model_dump() for origin in document.active_origins
                                 if origin.path.startswith(prefix) and origin.path[len(prefix):].split("/")[0] in keys])
            if kind == "plugin":
                for projection in ("effective", "saved", "inherited"):
                    for field, value in item[projection].items():
                        plugins[key].check(field, value)
        size += len(json.dumps(item, ensure_ascii=False).encode())
        if len(items) >= limit or size > 64 * 1024:
            if not items:
                raise ValueError("该设置超出显示预算，请在设置页查看")
            more = True
            break
        items.append(item)
    if identity is not None and not items:
        if domain == "task":
            raise ValueError(f"请用 search_settings(domain='task') 核对当前助手的任务 ID，可选 {', '.join(DERIVED_TASKS)}")
        raise ValueError("当前工作区没有该设置，请按稳定 ID 重新搜索")
    return {"gateway_id": document.gateway_id, "workspace_id": document.workspace_id, "agent_id": agent_id,
            "state": document.status.state, "pending_revision": document.status.pending_revision, "restart_required": document.status.restart_required,
            "items": items, "next_offset": offset + len(items) if more else None}


@dataclass(frozen=True)
class SettingsPreview:
    change: SettingsChange
    request_digest: str
    candidate_digest: str
    details: dict[str, object]
    plugin_digest: str | None = None
    inherited_overrides: tuple[tuple[str, str | None], ...] = ()


def field_edits(change: SettingsChange, schema: dict, scope: str, *, document=None) -> dict[tuple[str, ...], object]:
    root = field_root(schema, scope)
    edits = {parts(key): value for key, value in change.fields.items()}
    edits.update((parts(key), REMOVE) for key in change.remove)
    layers = () if document is None else (
        source_values(parse_source_text(document.jsonc), scope), document.source_effective,
        document.source_inherited, document.effective,
    )
    for path, value in edits.items():
        validate_edit(root, path, value, layers=layers)
    return edits


def edit_text(text: str, paths: dict, scope: str) -> tuple[str, dict, dict]:
    saved = source_values(parse_source_text(text), scope)
    before = _projection(saved, paths)
    for path, value in paths.items():
        location = source_path(path, scope)
        existing = resolve_pointer(saved, json_pointer(path), REMOVE)
        if path[-1] == "api_key" and existing is not REMOVE:
            raise ValueError("修改已有密钥请使用原凭据入口")
        if isinstance(existing, Mapping):
            raise ValueError("请按子字段路径编辑，避免替换已有对象的其他字段")  # noqa: TRY004 - 原值类型合法，拒绝整体覆盖。
        if value is not REMOVE:
            text = set_source_value(text, location, value)
        elif json_pointer(path)[1:] in before:
            text = remove_source_value(text, location)
    after = _projection(source_values(parse_source_text(text), scope), paths)
    if before == after:
        raise ValueError("所选来源没有需要修改的字段")
    return text, before, after


def _projection(values: Mapping, paths: dict) -> dict:
    result = {}
    for path in paths:
        key = json_pointer(path)
        value = resolve_pointer(values, key, REMOVE)
        if value is not REMOVE:
            result[key[1:]] = public_value(path, value)
    return result


def _profile_changes(active: ConfigSnapshot, candidate: ConfigSnapshot, source_key: str,
                     paths: dict, prior: dict, proposed: dict) -> tuple[dict, set[str]]:
    """源字段在 profiles 下，发布配置中的同一选项可能落到多个模型。"""
    profiles: dict[str, list[tuple[str, ...]]] = {}
    for path in paths:
        if path[0] == "profiles" and len(path) >= 2:
            profiles.setdefault(json_pointer(path[:2]), []).append(path)
    impacts = {}
    providers = set()
    if not profiles:
        return impacts, providers
    targets = {}
    unreferenced = set(profiles)
    for snapshot in (active, candidate):
        for target, node, ancestor in profile_consumers(snapshot, source_key):
            for path in profiles.get(ancestor.location.pointer, ()):
                unreferenced.discard(ancestor.location.pointer)
                if target[0] == "llm":
                    providers.add(target[2])
                # 一次新建整份定义时已有来源差异，只列出引用它的目标，避免展开全部选项。
                if path[2:3] != ("settings",) or len(path) < 4:
                    impacts[json_pointer(target)] = "referenced"
                    continue
                options = path[3:]
                if target[0] == "tooling" and options[0] != "network":
                    continue
                effective_path = (*target, "options", *options) if target[0] == "llm" else (*target, *options)
                targets[effective_path] = snapshot is candidate and profile_overridden(node, ancestor, options)
    for pointer in sorted(unreferenced):
        impacts[pointer] = "unreferenced"
    for path, overridden in targets.items():
        pointer = json_pointer(path)
        before = resolve_pointer(active.effective_values, pointer, REMOVE)
        after = resolve_pointer(candidate.effective_values, pointer, REMOVE)
        for result, value in ((prior, before), (proposed, after)):
            if value is not REMOVE:
                result[pointer[1:]] = public_value(path, redact_source_payload(value, path))
        state = "unchanged" if before == after else "changed"
        impacts[pointer] = "overridden" if overridden and state == "unchanged" else state
    return impacts, providers


def _draft(document: ConfigSourceDocumentDTO, change: SettingsChange,
           operation_id: str, plugin: PluginFields | None) -> tuple[ConfigSourceEditRequest, dict, dict, dict]:
    expected = change.target.source_key if change.target else WORKSPACE_SOURCE
    if not document.writable or document.source_key != (expected or WORKSPACE_SOURCE):
        raise ValueError("当前工作区来源不可写，请在设置页选择来源")
    if change.plugin is not None:
        if plugin is None:
            raise ConfigConflictError("缺少插件字段声明")
        paths = {(*plugin.path, *parts("/" + change.plugin.field)): change.plugin.value}
    elif change.plugin_action is not None:
        raise ValueError("插件管理动作由插件设置入口预检")
    else:
        paths = field_edits(change, document.json_schema, "workspace", document=document)
    text, before, after = edit_text(document.jsonc, paths, "workspace")
    if change.plugin and plugin:
        for value in before.values():
            plugin.check(change.plugin.field, value)
    return _source_request(document, text, operation_id), before, after, paths


def _source_request(document: ConfigSourceDocumentDTO, text: str, operation_id: str) -> ConfigSourceEditRequest:
    return ConfigSourceEditRequest(
        gateway_id=document.gateway_id, workspace_id=document.workspace_id, source_key=document.source_key,
        jsonc=text, base_file_digest=document.file_digest, base_layer_revision=document.layer_revision,
        base_layer_digest=document.layer_digest, expected_active_revision=document.active_revision,
        expected_active_digest=document.active_digest, idempotency_key=operation_id,
    )


async def _preflight(service: ConfigService, document: ConfigSourceDocumentDTO, request: ConfigSourceEditRequest) -> ConfigSnapshot:
    snapshot = await service.preflight_source_snapshot(source_key=request.source_key, gateway_id=request.gateway_id, request=request)
    if workspace_plugin_entries(snapshot.read_only) != workspace_plugin_entries(service.get_active_snapshot().read_only):
        raise ConfigConflictError("候选将改变 plugins.runtime.entries，必须通过具名插件操作核对运行管理权限")
    if any(file.digest != document.source_baseline[snapshot.graph.source_keys[uri]].file_digest
           for uri, path in snapshot.graph.source_locations.items()
           if (file := snapshot.graph.dependencies.get(path)) is not None):
        raise ConfigConflictError("工作区来源依赖在预览期间已变化")
    return snapshot


async def preview_settings(service: ConfigService, document: ConfigSourceDocumentDTO, agent_id: str,
                           change: SettingsChange, operation_id: str) -> SettingsPreview | ModelActionPreview:
    active = service.get_active_snapshot()
    if document.status.state not in {None, "active", "discarded"} or document.active_digest != active.revision:
        raise ConfigConflictError("存在待处理配置或活动版本变化，请先在设置页核对")
    # 禁止一并应用别人刚写入、尚未由配置服务发布的设置。
    for source in active.source_details:
        if source.uri is not None:
            baseline = document.source_baseline.get(source.source_key)
            if baseline is None or source.layer_digest != baseline.file_digest:
                raise ConfigConflictError("配置文件与已生效来源不同，请先核对待应用内容")
    if change.model_action:
        return await preview_model_action(service, document, change.model_action)
    plugin = await plugin_edit_contract(service, document, change.plugin) if change.plugin else None
    request, before, after, paths = _draft(document, change, operation_id, plugin)
    snapshot = await _preflight(service, document, request)
    # 所有实际目的地均来自同一个已校验候选，包括本次新建的 Provider 和备用模型。
    values = snapshot.to_dict()
    outbound_impacts: list[dict[str, object]] = []
    plans = {p[2] for p in paths if p[:2] == ("llm", "model_plans") and len(p) >= 3}
    agents = {p[1] for p in paths if p[0] == "agents" and len(p) >= 2}

    def touched(prefix: tuple[str, ...]) -> bool:
        return any(p[:len(prefix)] == prefix or prefix[:len(p)] == p for p in paths)

    def destination(plan_id: str, *, preferred_only: bool = False) -> str:
        refs = []
        members = LlmResolution.plan_members(values, plan_id)
        for ref, _ in members[:1] if preferred_only else members:
            node = snapshot.graph.resolve_model(ref.provider_id, ref.model_id)
            endpoint = public_endpoint(node.settings["model_options"]["endpoint"])
            refs.append(f"{ref.provider_id}/{ref.model_id} ({endpoint})")
        return f"{plan_id} → " + "、".join(refs)

    inherited_overrides = {}
    for key in sorted(agents):
        agent = values["agents"].get(key, {})
        tasks = agent.get("derived_tasks", {})
        inherited_plan = None
        for task, definition in DERIVED_TASKS.items():
            data = definition.settings(tasks)
            configured = data.get("model_plan_id")
            follows_default = configured is None and data.get("enabled")
            if not (touched(("agents", key, "derived_tasks", *definition.path))
                    or (follows_default and touched(("agents", key, "model_plan_id")))):
                continue
            if not data.get("enabled"):
                outbound_impacts.append({"kind": "derived_task", "agent_id": key, "task": task,
                                         "enabled": False, "verified": True, "may_charge": False,
                                         "summary": f"{key} · {task} 已关闭"})
                continue
            with service.use_snapshot(snapshot):
                if configured is not None:
                    plan = service.effective_model_plan_id(key, configured)
                else:
                    if inherited_plan is None:
                        with service.publication_lock:
                            inherited_plan = service.effective_model_plan_id(key, None)
                            inherited_overrides[key] = service.get_workspace_model_plan_overrides().get(key)
                    plan = inherited_plan
                if task == "idle":
                    idle = service.get_agent_derived_tasks(key).idle_compaction
                    exposure = f"会话历史，静默 {idle.quiet_seconds} 秒，触发条件 {idle.trigger}"
                elif task == "composer_predictions":
                    exposure = "输入草稿与会话上下文"
                else:
                    scope = service.get_agent_derived_tasks(key).session_naming.input_scope
                    exposure = "最近会话上下文" if scope == "recent_context" else "最新用户消息"
            target = destination(plan, preferred_only=definition.preferred_only)
            outbound_impacts.append({"kind": "derived_task", "agent_id": key, "task": task,
                                     "enabled": True, "input_scope": exposure,
                                     "model_plan_id": plan, "destination": target,
                                     "verified": True, "authorization": "not_checked", "tested": False,
                                     "may_charge": True, "summary": f"{key} · {task} · {exposure} → {target}"})
            if not definition.preferred_only:
                plans.discard(plan)
    for key in sorted(agents):
        plan_id = values["agents"][key].get("model_plan_id")
        if plan_id and touched(("agents", key, "model_plan_id")):
            outbound_impacts.append({"kind": "agent_model_plan", "agent_id": key,
                                     "model_plan_id": plan_id,
                                     "destination": destination(plan_id), "verified": True,
                                     "may_charge": True,
                                     "summary": f"{key} · 新会话消息与上下文 → {destination(plan_id)}"})
            plans.discard(plan_id)
        if touched(("agents", key, "instructions")):
            outbound_impacts.append({"kind": "agent_instruction", "agent_id": key,
                                     "verified": True, "may_charge": False,
                                     "summary": f"{key} · 新指令将随该 Agent 后续模型请求发送"})
    prior = _projection(document.effective, paths)
    proposed = _projection(values, paths)
    impacts, providers = _profile_changes(active, snapshot, document.source_key, paths, prior, proposed)
    for key in values["llm"]["providers"]:
        if key not in providers and not touched(("llm", "providers", key, "config_ref")):
            continue
        options = snapshot.graph.resolve_provider(key).settings["model_options"]
        endpoint = public_endpoint(options["endpoint"])
        authorization = "not_checked" if options.get("auth") or options.get("api_key") else "unbound"
        outbound_impacts.append({"kind": "provider_connection", "provider_id": key,
                                 "provider": options.get("custom_llm_provider"), "endpoint": endpoint,
                                 "authorization": authorization, "tested": False, "verified": True,
                                 "may_charge": False, "summary": f"{key} · 后续请求发送至 {endpoint}，未测试"})
    for plan in sorted(plans):
        outbound_impacts.append({"kind": "model_plan", "model_plan_id": plan,
                                 "destination": destination(plan), "verified": True,
                                 "may_charge": True,
                                 "summary": f"方案使用者的消息与上下文 → {destination(plan)}"})
    outbound = [str(item["summary"]) for item in outbound_impacts]
    details = {
        "target": f"Gateway {document.gateway_id} / Workspace {document.workspace_id}",
        "scope": f"{source_scope(request.source_key)} · " + ("、".join(sorted(agents)) or "配置来源"),
        "source_diff": f"{json.dumps(before, ensure_ascii=False)} → {json.dumps(after, ensure_ascii=False)}",
        "effective_diff": f"{json.dumps(prior, ensure_ascii=False)} → {json.dumps(proposed, ensure_ascii=False)}",
        "outbound": "；".join(outbound) or "仅保存定义，本次不会测试或调用模型",
        "activation": "保存并应用后在下次满足触发条件时使用，当前任务不变。模型调用可能产生费用。",
        "target_info": {"gateway_id": document.gateway_id, "workspace_id": document.workspace_id},
        "source_info": {"source_key": request.source_key, "writable": document.writable,
                        "layer_revision": document.layer_revision, "layer_digest": document.layer_digest},
        "source_changes": {"before": before, "after": after, "paths": [json_pointer(path) for path in paths]},
        "effective_changes": {"before": prior, "after": proposed},
        "outbound_impacts": outbound_impacts,
        "activation_conditions": {"when": "after_save_and_apply", "current_execution_unchanged": True,
                                  "may_charge": any(item["may_charge"] for item in outbound_impacts)},
    }
    if impacts:
        details["profile_impacts"] = impacts
    if change.plugin and plugin:
        for value in (*prior.values(), *proposed.values()):
            plugin.check(change.plugin.field, value)
        impact = "由目标 Gateway 校验插件配置，不授予工具执行权限"
        details.update(scope=f"{request.source_key} · 插件 {change.plugin.identity}",
                       outbound=impact,
                       activation="保存后按工作区插件绑定应用，可能重新准备插件实例。",
                       outbound_impacts=[{"kind": "plugin_configuration", "identity": change.plugin.identity,
                                           "verified": True, "may_charge": False, "may_restart_plugin": True,
                                           "summary": impact}],
                       activation_conditions={"when": "after_save_and_apply", "current_execution_unchanged": True,
                                              "may_charge": False, "may_restart_plugin": True})
    if change.remove:
        origins = {origin.path: origin.source_key for origin in document.source_inherited_origins
                   if origin.path in {json_pointer(path) for path in paths}}
        details["source_changes"] = {**details["source_changes"], "inherited_origins": origins}
        details["effective_diff"] += " · 恢复来源 " + json.dumps(origins, ensure_ascii=False)
    if len(json.dumps(details, ensure_ascii=False).encode()) > 32768:
        details["source_diff"] = f"{len(paths)} 个来源字段的完整差异见 source_changes"
        details["effective_diff"] = f"{len(paths)} 个生效字段的完整差异见 effective_changes"
    if len(json.dumps(details, ensure_ascii=False).encode()) > 32768:
        raise ValueError("变更超出预览展示范围，请拆分后预览")
    return SettingsPreview(change, config_revision(request.model_dump()), snapshot.revision, details,
                           plugin.digest if plugin else None, tuple(inherited_overrides.items()))


async def apply_settings(service: ConfigService, document: ConfigSourceDocumentDTO, agent_id: str,
                         preview: SettingsPreview, operation_id: str) -> ConfigSourceDocumentDTO:
    change = preview.change.plugin
    plugin = await plugin_edit_contract(service, document, change) if change else None
    if plugin and plugin.digest != preview.plugin_digest:
        raise ConfigConflictError("插件配置声明已变化，请重新预览")
    request, _, _, _ = _draft(document, preview.change, operation_id, plugin)
    if config_revision(request.model_dump()) != preview.request_digest:
        raise ConfigConflictError("配置基线已改变，请重新预览")
    return await service.save_source_edit(
        source_key=request.source_key, gateway_id=request.gateway_id, request=request,
        expected_candidate_digest=preview.candidate_digest, expected_model_plan_overrides=preview.inherited_overrides,
    )
