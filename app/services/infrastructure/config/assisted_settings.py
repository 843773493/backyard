"""对话仅可操作已声明的工作区设置。来源正文和凭据不进入工具结果。"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.config_sources import config_revision
from app.schemas.internal_v2.config import (
    ConfigSourceDocumentDTO,
    ConfigSourceEditRequest,
    ConfigSourceValues,
)
from app.schemas.internal_v2.model_reference import ModelReferenceDTO
from app.services.infrastructure.config.assisted_models import (
    ModelAction,
    ModelActionPreview,
    preview_model_action,
)
from app.services.infrastructure.config.assisted_plugins import (
    PluginAction,
    PluginChange,
    PluginFields,
    plugin_edit_contract,
)
from app.services.infrastructure.config.llm_catalog import (
    CHATGPT_TEMPLATE,
    public_endpoint,
)
from app.services.infrastructure.config.llm_resolution import LlmResolution
from app.services.infrastructure.config.source_document import (
    parse_source_text,
    remove_source_value,
    set_source_value,
)
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.config.workspace_plugins import (
    workspace_plugin_entries,
)

if TYPE_CHECKING:
    from app.services.infrastructure.config.snapshot import ConfigSnapshot
    from app.services.infrastructure.config_service import ConfigService

WORKSPACE_SOURCE = "workspace_root_mutable_override"
Domain = Literal["provider", "model", "model_plan", "agent", "task", "plugin"]
Task = Literal["automatic", "suggestion", "composer_predictions", "idle"]
_TASKS = {
    "automatic": (("session_naming", "automatic"), "后台自动命名 Automatic session title"),
    "suggestion": (("session_naming", "suggestion"), "重命名推荐 Rename suggestion"),
    "composer_predictions": (("composer_predictions",), "消息预测 Composer predictions"),
    "idle": (("context_compaction", "idle"), "静默压缩 Idle context compaction"),
}


Identity = Annotated[str, Field(pattern=r"^[a-zA-Z0-9._-]{1,64}$")]
Label = Annotated[str, Field(min_length=1, max_length=100)]


class _Change(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class NewConnection(_Change):
    endpoint: str = Field(min_length=1, max_length=512)
    custom_llm_provider: Identity
    protocol: Literal["chat_completions", "responses", "anthropic_messages"]

    @model_validator(mode="after")
    def validate_destination(self) -> NewConnection:
        url = urlsplit(self.endpoint)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or url.query or url.fragment or "\\" in self.endpoint):
            raise ValueError("只接受不含凭据、查询和片段的 HTTP(S) 地址")
        return self


class ProviderChange(_Change):
    name: Label
    connection: NewConnection | None = None


class ModelChange(_Change):
    provider_id: Identity
    model_id: Identity
    name: Label | None = None
    model: str | None = Field(default=None, min_length=1, max_length=200)


class PlanChange(_Change):
    name: Label | None = None
    primary: ModelReferenceDTO | None = None
    fallbacks: list[ModelReferenceDTO] | None = Field(default=None, max_length=8)


class DerivedChange(_Change):
    enabled: bool | None = None
    model_plan_id: Identity | None = None


class AgentChange(_Change):
    name: Label | None = None
    system_prompt: str | None = Field(default=None, min_length=1, max_length=4000)
    model_plan_id: Identity | None = None
    tasks: dict[Task, DerivedChange] = Field(default_factory=dict)


class SettingsChange(DerivedChange):
    plugin: PluginChange | None = None
    plugin_action: PluginAction | None = None
    model_action: ModelAction | None = None
    task: Task | None = None
    clear_override: bool = False
    providers: dict[Identity, ProviderChange] = Field(default_factory=dict, max_length=4)
    models: list[ModelChange] = Field(default_factory=list, max_length=100)
    model_plans: dict[Identity, PlanChange] = Field(default_factory=dict, max_length=8)
    agents: dict[Identity, AgentChange] = Field(default_factory=dict, max_length=4)
    draft_action: Literal["stage", "replace", "undo", "discard", "finalize"] | None = None
    draft_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    draft_revision: int | None = Field(default=None, ge=1)
    draft_change: dict | None = None
    field_path: str | None = Field(default=None, min_length=1, max_length=512)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)

    @model_validator(mode="after")
    def validate_operation(self) -> SettingsChange:
        if self.draft_action is not None:
            if any((self.plugin, self.plugin_action, self.model_action, self.task, self.enabled is not None,
                    self.model_plan_id is not None, self.clear_override, self.providers, self.models,
                    self.model_plans, self.agents)):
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
        direct = self.enabled is not None or self.model_plan_id is not None
        if (self.task is not None) != (direct or self.clear_override) or direct and self.clear_override:
            raise ValueError("请选择设置字段或清除本层覆盖")
        definitions = bool(self.task or self.providers or self.models or self.model_plans or self.agents)
        if sum((self.plugin is not None, self.plugin_action is not None, self.model_action is not None, definitions)) != 1:
            raise ValueError("请单独提交插件字段、模型操作或设置变更")
        return self


def _fields(values: Mapping, path: tuple[str, ...], keys: tuple[str, ...]) -> dict:
    for part in path:
        values = values.get(part, {})
    return {key: values[key] for key in keys if key in values}


def _objects(values: Mapping, domain: Domain | None, plugins: dict[str, PluginFields]) -> Iterator[tuple[str, str, tuple[str, ...], tuple[str, ...]]]:
    llm = values["llm"]
    if domain in (None, "agent"):
        for key in sorted(values["agents"]):
            yield "agent", key, ("agents", key), ("name", "model_plan_id")
    if domain in (None, "task"):
        for key, (suffix, _) in _TASKS.items():
            yield "task", key, suffix, ("enabled", "model_plan_id")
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
        yield "plugin", identity, plugin.path, tuple(plugin.fields)


def _public_values(values: Mapping, kind: str, path: tuple[str, ...], keys: tuple[str, ...]) -> dict:
    result = _fields(values, path, keys)
    if kind == "model_plan" and "primary" in result:
        # 方案成员可能包含请求覆盖，只交付稳定模型引用。
        result["primary"] = _fields(result["primary"], (), ("provider_id", "model_id"))
        result["fallbacks"] = [_fields(item, (), ("provider_id", "model_id")) for item in result.get("fallbacks", [])]
    if kind == "task":
        result.setdefault("enabled", False)
    return result


def query_settings(document: ConfigSourceValues, agent_id: str, *, domain: Domain | None,
                   plugins: dict[str, PluginFields] | None = None, plugin_writable: bool = False,
                   identity: str | None = None, query: str = "", offset: int = 0, limit: int = 10) -> dict:
    values = document.effective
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
        name = _TASKS[key][1] if kind == "task" else effective.get("name", "")
        if kind == "plugin":
            name = key
        label = {"provider": "服务商", "model": "模型", "model_plan": "模型方案", "agent": "智能体", "task": "派生任务", "plugin": "插件"}[kind]
        if query.casefold() not in f"{label} {kind} {key} {name} {keys if kind == 'plugin' else ''}".casefold():
            continue
        matched += 1
        if matched <= offset:
            continue
        item = {"domain": kind, "id": key, "name": name, "fields": keys, "scope": "workspace",
                "writable_source": document.source_key if document.writable else None}
        if kind == "plugin":
            plugin = plugins[key]
            item["fields"] = {field: {"type": spec["type"], "writable": plugin_writable and document.writable and plugin.writable(field)}
                              for field, spec in plugin.fields.items()}
            if not any(field["writable"] for field in item["fields"].values()):
                item["writable_source"] = None
        if identity is not None:
            prefix = "/" + "/".join(path) + "/"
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


def _task_changes(change: SettingsChange, agent_id: str) -> Iterator[tuple[str, Task, DerivedChange]]:
    if change.task is not None:
        yield agent_id, change.task, change
    for key, agent in change.agents.items():
        for task, patch in agent.tasks.items():
            if key == agent_id and task == change.task:
                raise ValueError("同一任务不能重复指定")
            yield key, task, patch


def _edits(document: ConfigSourceDocumentDTO, agent_id: str, change: SettingsChange,
           operation_id: str) -> dict[tuple[str, ...], object]:
    """只生成明确声明的叶值，不允许编辑已有绑定、命令、权限或任意父节点。"""
    values = document.effective
    llm = values["llm"]
    edits = {}
    for key, provider in change.providers.items():
        path = ("llm", "providers", key)
        if key in llm["providers"]:
            if provider.connection:
                raise ValueError("已有服务地址和凭据绑定只能通过设置页修改")
            edits[(*path, "name")] = provider.name
            continue
        if not provider.connection:
            raise ValueError("新增 Provider 需要明确服务地址、适配器和协议")
        connection = provider.connection
        profile = f"provider-{operation_id[:16]}-{key}"
        if profile in parse_source_text(document.jsonc).get("profiles", {}):
            raise ConfigConflictError("目标配置节点已存在")
        options = {"endpoint": connection.endpoint, "custom_llm_provider": connection.custom_llm_provider,
                   "api_mode": {"protocol": connection.protocol}}
        if connection.custom_llm_provider == "chatgpt":
            if (connection.endpoint, connection.protocol) != CHATGPT_TEMPLATE:
                raise ValueError("ChatGPT OAuth 仅支持原服务模板")
            options["auth"] = {"type": "oauth", "method": "chatgpt"}
            options["api_mode"]["streaming"] = True
        else:
            options["api_key"] = ""
        edits[("profiles", profile)] = {"extends": "context:workspace", "settings": {"model_options": options}}
        edits[path] = {"name": provider.name, "config_ref": f"#/profiles/{profile}", "models": {}}
    seen = set()
    for model in change.models:
        path = ("llm", "providers", model.provider_id, "models", model.model_id)
        if path in seen:
            raise ValueError("模型身份重复")
        seen.add(path)
        fields = model.model_dump(exclude={"provider_id", "model_id"}, exclude_none=True)
        if not fields:
            raise ValueError("模型未指定变更字段")
        current = llm["providers"].get(model.provider_id, {}).get("models", {})
        if model.model_id not in current:
            fields["config_ref"] = f"context:provider/{model.provider_id}"
        for field, value in fields.items():
            edits[(*path, field)] = value
    for key, plan in change.model_plans.items():
        current = llm["model_plans"].get(key, {})
        for field, value in plan.model_dump(exclude_none=True).items():
            if field != "name":
                members = [current.get("primary", {})] if field == "primary" else current.get("fallbacks", [])
                if any("request_options" in member for member in members):
                    raise ValueError("该方案包含请求覆盖，请在设置页核对后修改成员")
            edits[("llm", "model_plans", key, field)] = value
    for key, agent in change.agents.items():
        path = ("agents", key)
        for field in ("name", "model_plan_id"):
            if (value := getattr(agent, field)) is not None:
                edits[(*path, field)] = value
        if agent.system_prompt is not None:
            if values["agents"].get(key, {}).get("instructions", {}).get("system_prompt_file"):
                raise ValueError("文件型指令只允许在设置页修改")
            edits[(*path, "instructions", "system_prompt")] = agent.system_prompt
    for key, task, patch in _task_changes(change, agent_id):
        path = ("agents", key, "derived_tasks", *_TASKS[task][0])
        for field in ("enabled", "model_plan_id"):
            if (value := getattr(patch, field)) is not None or patch is change and change.clear_override:
                edits[(*path, field)] = value
    if not edits:
        raise ValueError("未指定变更字段")
    return edits


def _projection(values: Mapping, paths: dict, *, source: bool) -> dict:
    result = {}
    for path in paths:
        if path[0] == "profiles":
            continue
        key = "/".join(path)
        leaf = _fields(values, path[:-1], (path[-1],))
        if path[-1] not in leaf:
            continue
        value = leaf[path[-1]]
        if path[0] == "agents" and path[-1] == "system_prompt" and value is not None:
            value = {"length": len(value), "digest": config_revision({"text": value})}
        if path[0] == "agents" and path[-1] == "enabled" and not source and value is None:
            value = False
        if path[:2] == ("llm", "providers") and len(path) == 3:
            value = _fields(value, (), ("name",))
        result[key] = value
    return result


def _draft(document: ConfigSourceDocumentDTO, agent_id: str, change: SettingsChange,
           operation_id: str, plugin: PluginFields | None) -> tuple[ConfigSourceEditRequest, dict, dict, dict]:
    if not document.writable or document.source_key != WORKSPACE_SOURCE:
        raise ValueError("当前工作区来源不可写，请在设置页选择来源")
    if change.plugin is not None:
        if plugin is None:
            raise ConfigConflictError("缺少插件字段声明")
        paths = {(*plugin.path, change.plugin.field): change.plugin.value}
    elif change.plugin_action is not None:
        raise ValueError("插件管理动作由插件设置入口预检")
    else:
        paths = _edits(document, agent_id, change, operation_id)
    text = document.jsonc
    before = _projection(parse_source_text(text)["settings"].get("workspace", {}), paths, source=True)
    for path, value in paths.items():
        location = path if path[0] == "profiles" else ("settings", "workspace", *path)
        if value is not None:
            text = set_source_value(text, location, value)
        elif "/".join(path) in before:
            text = remove_source_value(text, location)
    after = _projection(parse_source_text(text)["settings"].get("workspace", {}), paths, source=True)
    if change.plugin and plugin:
        for value in before.values():
            plugin.check(change.plugin.field, value)
    if before == after:
        raise ValueError("所选来源没有需要修改的字段")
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
    request, before, after, paths = _draft(document, agent_id, change, operation_id, plugin)
    snapshot = await _preflight(service, document, request)
    # 所有实际目的地均来自同一个已校验候选，包括本次新建的 Provider 和备用模型。
    values = snapshot.to_dict()
    outbound_impacts: list[dict[str, object]] = []
    plans = set(change.model_plans)

    def destination(plan_id: str) -> str:
        refs = []
        for ref, _ in LlmResolution.plan_members(values, plan_id):
            node = snapshot.graph.resolve_model(ref.provider_id, ref.model_id)
            endpoint = public_endpoint(node.settings["model_options"]["endpoint"])
            refs.append(f"{ref.provider_id}/{ref.model_id} ({endpoint})")
        return f"{plan_id} → " + "、".join(refs)

    for key, task, _ in _task_changes(change, agent_id):
        settings = values["agents"][key].get("derived_tasks", {})
        data = _fields(settings, _TASKS[task][0], ("enabled", "model_plan_id", "quiet_after", "trigger"))
        if not data.get("enabled"):
            outbound_impacts.append({"kind": "derived_task", "agent_id": key, "task": task,
                                     "enabled": False, "verified": True, "may_charge": False,
                                     "summary": f"{key} · {task} 已关闭"})
            continue
        plan = data.get("model_plan_id")
        if not plan:
            raise ValueError("启用前请明确选择模型方案")
        if task == "idle":
            with service.use_snapshot(snapshot):
                idle = service.get_agent_derived_tasks(key).idle_compaction
            exposure = f"会话历史，静默 {idle.quiet_seconds} 秒，触发条件 {idle.trigger}"
        elif task == "composer_predictions":
            exposure = "输入草稿与会话上下文"
        else:
            with service.use_snapshot(snapshot):
                scope = service.get_agent_derived_tasks(key).session_naming.input_scope
            exposure = "最近会话上下文" if scope == "recent_context" else "最新用户消息"
        outbound_impacts.append({"kind": "derived_task", "agent_id": key, "task": task,
                                 "enabled": True, "input_scope": exposure,
                                 "model_plan_id": plan, "destination": destination(plan),
                                 "verified": True, "authorization": "not_checked", "tested": False,
                                 "may_charge": True,
                                 "summary": f"{key} · {task} · {exposure} → {destination(plan)}"})
        plans.discard(plan)
    for key, agent in change.agents.items():
        if agent.model_plan_id:
            outbound_impacts.append({"kind": "agent_model_plan", "agent_id": key,
                                     "model_plan_id": agent.model_plan_id,
                                     "destination": destination(agent.model_plan_id), "verified": True,
                                     "may_charge": True,
                                     "summary": f"{key} · 新会话消息与上下文 → {destination(agent.model_plan_id)}"})
            plans.discard(agent.model_plan_id)
        if agent.system_prompt is not None:
            outbound_impacts.append({"kind": "agent_instruction", "agent_id": key,
                                     "verified": True, "may_charge": False,
                                     "summary": f"{key} · 新指令将随该 Agent 后续模型请求发送"})
    for key, provider in change.providers.items():
        if provider.connection:
            after[f"llm/providers/{key}/connection"] = provider.connection.model_dump()
            if provider.connection.custom_llm_provider == "chatgpt":
                authorization = "not_checked"
                summary = f"{key} · 后续使用目标机 Codex 登录，授权状态未验证"
            else:
                authorization = "unbound"
                summary = f"{key} · 未绑定凭据，未测试"
            outbound_impacts.append({"kind": "provider_connection", "provider_id": key,
                                     "provider": provider.connection.custom_llm_provider,
                                     "endpoint": public_endpoint(provider.connection.endpoint),
                                     "authorization": authorization, "tested": False,
                                     "verified": True, "may_charge": False, "summary": summary})
    for plan in sorted(plans):
        outbound_impacts.append({"kind": "model_plan", "model_plan_id": plan,
                                 "destination": destination(plan), "verified": True,
                                 "may_charge": True,
                                 "summary": f"方案使用者的消息与上下文 → {destination(plan)}"})
    outbound = [str(item["summary"]) for item in outbound_impacts]
    prior = _projection(document.effective, paths, source=False)
    proposed = _projection(values, paths, source=False)
    details = {
        "target": f"Gateway {document.gateway_id} / Workspace {document.workspace_id}",
        "scope": f"{request.source_key} · " + ("、".join(sorted({agent_id, *change.agents})) if change.task or change.agents else "模型目录"),
        "source_diff": f"{json.dumps(before, ensure_ascii=False)} → {json.dumps(after, ensure_ascii=False)}",
        "effective_diff": f"{json.dumps(prior, ensure_ascii=False)} → {json.dumps(proposed, ensure_ascii=False)}",
        "outbound": "；".join(outbound) or "仅保存定义，本次不会测试或调用模型",
        "activation": "保存并应用后在下次满足触发条件时使用，当前任务不变。模型调用可能产生费用。",
        "target_info": {"gateway_id": document.gateway_id, "workspace_id": document.workspace_id},
        "source_info": {"source_key": request.source_key, "writable": document.writable,
                        "layer_revision": document.layer_revision, "layer_digest": document.layer_digest},
        "source_changes": {"before": before, "after": after, "paths": ["/" + "/".join(path) for path in paths]},
        "effective_changes": {"before": prior, "after": proposed},
        "outbound_impacts": outbound_impacts,
        "activation_conditions": {"when": "after_save_and_apply", "current_execution_unchanged": True,
                                  "may_charge": any(item["may_charge"] for item in outbound_impacts)},
    }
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
    if change.clear_override:
        origins = {origin.path: origin.source_key for origin in document.source_inherited_origins
                   if origin.path in {"/" + "/".join(path) for path in paths}}
        details["source_changes"] = {**details["source_changes"], "inherited_origins": origins}
        details["effective_diff"] += " · 恢复来源 " + json.dumps(origins, ensure_ascii=False)
    if len(json.dumps(details, ensure_ascii=False).encode()) > 32768:
        details["source_diff"] = f"{len(paths)} 个来源字段的完整差异见 source_changes"
        details["effective_diff"] = f"{len(paths)} 个生效字段的完整差异见 effective_changes"
    if len(json.dumps(details, ensure_ascii=False).encode()) > 32768:
        raise ValueError("变更超出预览展示范围，请拆分后预览")
    return SettingsPreview(change, config_revision(request.model_dump()), snapshot.revision, details, plugin.digest if plugin else None)


async def apply_settings(service: ConfigService, document: ConfigSourceDocumentDTO, agent_id: str,
                         preview: SettingsPreview, operation_id: str) -> ConfigSourceDocumentDTO:
    change = preview.change.plugin
    plugin = await plugin_edit_contract(service, document, change) if change else None
    if plugin and plugin.digest != preview.plugin_digest:
        raise ConfigConflictError("插件配置声明已变化，请重新预览")
    request, _, _, _ = _draft(document, agent_id, preview.change, operation_id, plugin)
    if config_revision(request.model_dump()) != preview.request_digest:
        raise ConfigConflictError("配置基线已改变，请重新预览")
    return await service.save_source_edit(source_key=request.source_key, gateway_id=request.gateway_id,
                                          request=request, expected_candidate_digest=preview.candidate_digest)
