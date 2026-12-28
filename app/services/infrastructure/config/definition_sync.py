"""一次性导入只传可携带的配置字段，认证、文件和本机引用留在各自的 owner。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from copy import deepcopy
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from app.core.secret_values import looks_like_secret_value
from app.schemas.internal_v2.config import (
    ConfigDefinitionDraft,
    ConfigDefinitionKind,
)
from app.services.infrastructure.config.source_document import set_source_value
from configs.inheritance import ConfigGraph
from configs.inheritance.values import ResolvedNode, json_pointer, thaw
from configs.runtime import merge_json_objects

_PATHS: dict[ConfigDefinitionKind, tuple[str, ...]] = {"providers": ("llm", "providers"), "model_plans": ("llm", "model_plans"), "agents": ("agents",)}
_PORTABLE_PARAMETERS = {
    "temperature", "top_p", "max_output_tokens", "max_tokens", "max_completion_tokens", "reasoning_effort",
    "frequency_penalty", "presence_penalty", "seed", "top_k", "stop", "stop_sequences",
}
_PRIVATE_REFERENCE = re.compile(
    r"\$\{[^}]+\}|\b(?:secret:|env:|backyard-redacted:|file://)"
    r"|\bhttps?://[^\s/]*@|\b(?:authorization|api[_-]?key|access[_-]?token)\s*[:=]\s*\S"
    r"|(?<![\w:/])(?:[a-z]:[\\/]|\\\\|~/|/(?:home|users|root|private|tmp|var|mnt|data\d*)/)",
    re.IGNORECASE,
)
_ID = re.compile(r"[a-zA-Z0-9._-]{1,64}")


# 固定对象逐层列出允许携带的成员。动态键只允许出现在已声明的映射内。
_API_MODE = {
    "": {"protocol", "model_info", "supports_reasoning", "request_features", "replay_policy", "streaming"},
    "model_info": {"max_input_tokens", "context_window", "supports_vision", "supports_video_input",
                   "supports_audio_input", "supports_audio_output", "supports_function_calling", "supports_reasoning"},
    "supports_reasoning": {"reasoning_content", "thinking_blocks", "reasoning_items"},
    "supports_reasoning.reasoning_items": {"summary", "encrypted_content"},
    "supports_reasoning.thinking_blocks": {"thinking", "redacted_thinking"},
    "request_features": {"prompt_cache_key"},
    "replay_policy": {"encrypted_content"},
}
_AGENT = {
    "": {"name", "description", "language", "timezone", "tags", "persona", "instructions", "model_plan_id",
         "derived_tasks", "model", "tools", "safety", "execution", "env"},
    "persona": {"role", "tone", "identity", "verbosity"},
    "instructions": {"system_prompt", "runtime_identity", "developer_prompt", "fallback_prompt"},
    "instructions.runtime_identity": {"description"},
    "derived_tasks": {"session_naming", "context_compaction", "composer_predictions"},
    "derived_tasks.session_naming": {"suggestion", "automatic", "instruction", "input_scope"},
    "derived_tasks.session_naming.suggestion": {"enabled", "model_plan_id"},
    "derived_tasks.session_naming.automatic": {"enabled", "model_plan_id"},
    "derived_tasks.context_compaction": {"idle"},
    "derived_tasks.context_compaction.idle": {"enabled", "model_plan_id", "quiet_after", "trigger"},
    "derived_tasks.composer_predictions": {"enabled", "model_plan_id"},
    "model": {"temperature", "top_p", "max_output_tokens", "reasoning_effort"},
    "tools": {"policy", "tool_choice", "timeout_ms", "allowlist", "denylist", "confirmation_required", "custom"},
    "tools.policy": {"rules", "restrictions"},
    "tools.policy.rules": {"by_origin", "by_kind", "by_group", "by_tool"},
    "tools.policy.restrictions": {"execution_disabled", "model_hidden", "confirmation_required"},
    "tools.custom": {"tool_id", "skills", "ui", "description"},
    "tools.custom.ui": {"activity"},
    "tools.custom.ui.activity": {"running"},
    "safety": {"policy_mode", "prompt_injection_protection", "pii_redaction", "refuse_secrets_exfiltration"},
    "execution": {"stream", "max_turns", "max_history_messages", "max_context_tokens", "require_delegated_report"},
    "env": {"mode", "region", "feature_flags"},
}
for _group in _AGENT["tools.policy.rules"]:
    _AGENT[f"tools.policy.rules.{_group}.*"] = {"execution_enabled", "model_visible", "confirmation_required", "limits"}
    _AGENT[f"tools.policy.rules.{_group}.*.limits"] = {"timeout_ms", "max_result_bytes"}


def _check_fields(value: object, fields: dict[str, set[str]], path: str = "") -> None:
    if isinstance(value, list):
        for item in value:
            _check_fields(item, fields, path)
    elif isinstance(value, dict):
        allowed = fields.get(path, set())
        for key, child in value.items():
            if path in {"env.feature_flags", "tools.custom.ui.activity.running"}:
                if not isinstance(child, bool if path == "env.feature_flags" else str):
                    raise ValueError(f"不可导入的映射值: {path}")
                continue
            if path + ".*" in fields:
                key = "*"
            elif key not in allowed:
                raise ValueError(f"配置包含未授权的导入字段，请在目标手动配置: {path or '根节点'}")
            _check_fields(child, fields, f"{path}.{key}" if path else key)


def _directory(graph: ConfigGraph, kind: ConfigDefinitionKind) -> Mapping[str, Mapping]:
    value = graph.resolve_scope().settings["workspace"]
    for key in _PATHS[kind]:
        value = value[key]
    return value


def _portable_request_options(value: dict) -> dict:
    if "parameters" not in value:
        return {}
    parameters = value["parameters"]
    return {"parameters": {key: parameter for key, parameter in parameters.items()
                           if key in _PORTABLE_PARAMETERS and isinstance(parameter, (int, float, str, list, type(None)))
                           and (not isinstance(parameter, list) or all(isinstance(item, str) for item in parameter))}}


def _portable_options(value: dict, label: str) -> dict:
    endpoint = value.get("endpoint")
    if not isinstance(endpoint, str):
        raise TypeError(f"{label} 缺少可同步的服务地址")
    parsed = urlsplit(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment:
        raise ValueError(f"{label} 的服务地址包含本机凭据、查询参数或不支持的协议，请在目标手动配置")
    _check_fields(value["api_mode"], _API_MODE)
    options = {key: value[key] for key in ("endpoint", "custom_llm_provider", "api_mode")}
    for field in ("mode", "supported_endpoints"):
        if field in value:
            options[field] = value[field]
    if "request_options" in value:
        options["request_options"] = _portable_request_options(value["request_options"])
    return options


def _portable_plan(value: dict, omitted: list[str] | None = None, prefix: str = "") -> dict:
    def member(item: dict, location: str) -> dict:
        result = {key: item[key] for key in ("provider_id", "model_id")}
        if "request_options" in item:
            result["request_options"] = _portable_request_options(item["request_options"])
            if omitted is not None and result["request_options"] != item["request_options"]:
                omitted.append(f"{prefix}/{location}/request_options")
        return result

    plan = {"name": value["name"], "primary": member(value["primary"], "primary")}
    if "fallbacks" in value:
        plan["fallbacks"] = [member(item, f"fallbacks/{index}") for index, item in enumerate(value["fallbacks"])]
    return plan


def _portable_agent(value: dict, label: str) -> dict:
    value = deepcopy(value)
    instructions = value.get("instructions", {})
    if instructions.get("system_prompt_file") or instructions.get("runtime_identity", {}).get("description_file"):
        raise ValueError(f"Agent {label} 引用了提示词文件，请在目标手动配置该 Agent")
    if any("factory" in item or item.get("options") for item in value.get("tools", {}).get("custom", [])):
        raise ValueError(f"Agent {label} 使用了自定义工具配置，请在目标手动配置该 Agent")
    # 空的本地文件引用也不跨端覆盖目标设置。
    instructions.pop("system_prompt_file", None)
    instructions.get("runtime_identity", {}).pop("description_file", None)
    for tool in value.get("tools", {}).get("custom", []):
        tool.pop("options", None)
    _check_fields(value, _AGENT)
    return value


def _reject_private_references(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _reject_private_references(key)
            _reject_private_references(item)
    elif isinstance(value, list):
        for item in value:
            _reject_private_references(item)
    elif isinstance(value, str) and (_PRIVATE_REFERENCE.search(value) or looks_like_secret_value(value)):
        raise ValueError("选中的定义含凭据、环境变量或本机路径，请在目标手动配置该项")


def export_definition_sync(
    graph: ConfigGraph, selections: list[str],
) -> tuple[dict[str, str], dict[str, object], list[str]]:
    catalog: dict[str, str] = {}
    result: dict[str, object] = {}
    omitted: list[str] = []

    def options(node: ResolvedNode, identity: str) -> dict:
        value = thaw(node.settings["model_options"])
        projected = _portable_options(value, identity)
        if projected.get("request_options") != value.get("request_options"):
            omitted.append(f"providers/{identity}/request_options")
        return projected

    for kind in _PATHS:
        entries = _directory(graph, kind)
        labels: dict[str, str] = {}
        requested = {key.removeprefix(kind + "/") for key in selections if key.startswith(kind + "/")}
        definitions: dict[str, object] = {}
        for identity, entry in entries.items():
            label = entry.get("name", identity)
            labels[identity] = label
            if kind == "providers":
                models = entry["models"]
                for key, model in models.items():
                    labels[f"{identity}/{key}"] = f'{label} / {model.get("name", key)}'
                chosen = models if identity in requested else {key: model for key, model in models.items()
                                                               if f"{identity}/{key}" in requested}
                if not chosen and identity not in requested:
                    continue
                definitions[identity] = {
                    "name": label,
                    "options": options(graph.resolve_provider(identity), identity),
                    "include_provider": identity in requested,
                    "models": {key: {
                        **{field: model[field] for field in ("name", "model") if field in model},
                        "options": options(graph.resolve_model(identity, key), f"{identity}/{key}"),
                    } for key, model in chosen.items()},
                }
            elif identity in requested:
                definitions[identity] = (_portable_plan(thaw(entry), omitted, f"{kind}/{identity}")
                                         if kind == "model_plans" else _portable_agent(thaw(entry), identity))
        catalog.update({f"{kind}/{key}": label for key, label in labels.items()})
        if definitions:
            result[kind] = definitions
    if set(selections).difference(catalog):
        raise ValueError("选中的配置定义已不存在，请重新选择")
    _reject_private_references(result if selections else catalog)
    return {} if selections else catalog, result, omitted


def _matches_fields(current: object, incoming: object) -> bool:
    """只比较本次显式携带的值，目标独有的可选参数仍由原节点提供。"""
    if isinstance(current, dict) and isinstance(incoming, dict):
        return all(key in current and _matches_fields(current[key], value) for key, value in incoming.items())
    return type(current) is type(incoming) and current == incoming


def plan_definition_sync(
    graph: ConfigGraph, definitions: dict[ConfigDefinitionKind, dict[str, dict[str, Any]]], jsonc: str,
) -> ConfigDefinitionDraft:
    _reject_private_references(definitions)
    draft = ConfigDefinitionDraft(jsonc=jsonc, additions=[], updates=[], credentials_missing=[],
                                  unchanged=[], changed_paths=[])
    for kind, directory in _PATHS.items():
        if entries := definitions.get(kind):
            _merge_definitions(graph, kind, directory, entries, draft)
    if not draft.additions and not draft.updates and not draft.unchanged:
        raise ValueError("请选择需要导入的配置")
    return draft


def _merge_definitions(
    graph: ConfigGraph, kind: ConfigDefinitionKind, directory: tuple[str, ...],
    definitions: dict[str, dict[str, Any]], draft: ConfigDefinitionDraft,
) -> None:
    current = _directory(graph, kind)
    path = ["settings", "workspace", *directory]

    def edit(destination: list[str], value: object) -> None:
        draft.jsonc = set_source_value(draft.jsonc, tuple(destination), value)
        draft.changed_paths.append(json_pointer(tuple(destination)))

    def merge(destination: list[str], old: object, new: object) -> None:
        if isinstance(old, dict) and isinstance(new, dict):
            for key, value in new.items():
                if key in old:
                    merge([*destination, key], old[key], value)
                else:
                    edit([*destination, key], value)
        elif not _matches_fields(old, new):
            edit(destination, new)

    def record(identity: str, exists: bool, start: int) -> None:
        changes = draft.unchanged if len(draft.changed_paths) == start else draft.updates if exists else draft.additions
        changes.append(f"{kind}/{identity}")

    def require_same_service(identity: str, node: ResolvedNode, options: dict) -> None:
        old = node.settings["model_options"]
        if any(old.get(key) != options[key] for key in ("endpoint", "custom_llm_provider")):
            raise ValueError(f"{identity} 的目标服务地址或适配器不同，请使用不同 ID 或在目标手动更改连接")

    def profile(options: dict, previous: ResolvedNode | None, existing_ref: str | None,
                parent: str | None = None) -> str:
        if previous is not None:
            old = thaw(previous.settings["model_options"])
            parent = parent or graph.node_reference(previous)
            if existing_ref and not existing_ref.startswith("context:provider/") and _matches_fields(old, options):
                return existing_ref
        profile_id = f"sync-{uuid4()}"
        value = {"settings": {"model_options": options}}
        if parent:
            value["extends"] = parent
        else:
            # 新连接没有可继承的目标凭据。空值使连接可保存，凭据以后由目标 owner 设置。
            value["settings"] = {"network": {}, "model_options": {"api_key": "", **options}}
        edit(["profiles", profile_id], value)
        return f"#/profiles/{profile_id}"

    for identity, entry in definitions.items():
        if not _ID.fullmatch(identity):
            raise ValueError("选中的配置定义 ID 无效")
        destination = [*path, identity]
        start = len(draft.changed_paths)
        if kind != "providers":
            portable = _portable_plan(entry) if kind == "model_plans" else _portable_agent(entry, identity)
            if portable != entry:
                label = "模型方案" if kind == "model_plans" else "Agent"
                raise ValueError(f"{label} 包含不可导入的字段")
            target = thaw(current.get(identity))
            if kind == "model_plans" and target and "fallbacks" in portable:
                # 数组顺序由导入方案决定。同一模型的目标专属选项不能按旧位置串给别的模型。
                previous = {(item["provider_id"], item["model_id"]): item for item in target.get("fallbacks", [])}
                portable["fallbacks"] = [
                    merge_json_objects(previous.get((item["provider_id"], item["model_id"]), {}), item)
                    for item in portable["fallbacks"]
                ]
            merge(destination, target, portable)
            record(identity, identity in current, start)
            continue

        if entry.keys() != {"name", "options", "include_provider", "models"} or type(entry["include_provider"]) is not bool:
            raise ValueError("Provider 导入字段无效")
        existing = thaw(current.get(identity))
        provider_node = graph.resolve_provider(identity) if existing is not None else None
        provider_options = _portable_options(entry["options"], identity)
        if provider_options != entry["options"]:
            raise ValueError("Provider 选项包含不可导入的字段")
        if provider_node is not None:
            require_same_service(identity, provider_node, provider_options)
        replace_provider = existing is None or entry["include_provider"]
        if replace_provider:
            provider_ref = profile(provider_options, provider_node, existing and existing["config_ref"])
            if existing is None:
                edit(destination, {"name": entry["name"], "config_ref": provider_ref, "models": {}})
            else:
                merge(destination, existing, {"name": entry["name"], "config_ref": provider_ref})
            record(identity, existing is not None, start)
            if not _has_credentials(provider_node):
                draft.credentials_missing.append(f"{kind}/{identity}")

        models = existing["models"] if existing is not None else {}
        target_provider = provider_options if replace_provider else thaw(provider_node.settings["model_options"])
        for model_id, model in entry["models"].items():
            if not _ID.fullmatch(model_id):
                raise ValueError("选中的模型 ID 无效")
            start = len(draft.changed_paths)
            model_identity = f"{identity}/{model_id}"
            model_node = graph.resolve_model(identity, model_id) if model_id in models else None
            model_options = _portable_options(model["options"], model_identity)
            if model.keys() - {"name", "model", "options"} or model_options != model["options"]:
                raise ValueError("模型选项包含不可导入的字段")
            if model_node is not None:
                require_same_service(model_identity, model_node, model_options)
            context = f"context:provider/{identity}"
            inherits_provider = (model_node is None and all(model_options[key] == target_provider.get(key)
                                                           for key in ("endpoint", "custom_llm_provider"))
                                 or model_id in models and models[model_id]["config_ref"] == context)
            if inherits_provider and _matches_fields(target_provider, model_options):
                reference = context
            else:
                reference = profile(model_options, model_node, models.get(model_id, {}).get("config_ref"),
                                    context if inherits_provider else None)
            item = {key: model[key] for key in ("name", "model") if key in model}
            merge([*destination, "models", model_id], models.get(model_id), {**item, "config_ref": reference})
            record(model_identity, model_id in models, start)
            credential_node = model_node or (provider_node if inherits_provider else None)
            if not _has_credentials(credential_node):
                draft.credentials_missing.append(f"{kind}/{model_identity}")


def _has_credentials(node: ResolvedNode | None) -> bool:
    options = node.settings.get("model_options", {}) if node is not None else {}
    return bool(options.get("api_key") or options.get("auth"))
