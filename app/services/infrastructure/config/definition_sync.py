"""设置同步只投影可携带的定义；目标的认证和配置引用留在原 owner。"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from app.schemas.internal_v2.config import (
    ConfigDefinitionKind,
    ConfigDefinitionSyncPreviewDTO,
)
from app.services.infrastructure.config.source_document import set_source_value
from configs.inheritance import ConfigGraph
from configs.inheritance.values import ResolvedNode, thaw

_PATHS = {"providers": ("llm", "providers"), "model_plans": ("llm", "model_plans"), "agents": ("agents",)}
_PORTABLE_PARAMETERS = {
    "temperature", "top_p", "max_output_tokens", "max_tokens", "max_completion_tokens", "reasoning_effort",
    "frequency_penalty", "presence_penalty", "seed", "top_k", "stop", "stop_sequences",
}
_PRIVATE_REFERENCE = re.compile(r"\$\{[^}]+\}|\b(?:secret:|env:|backyard-redacted:)")
_ID = re.compile(r"[a-zA-Z0-9._-]{1,64}")


def _directory(graph: ConfigGraph, kind: ConfigDefinitionKind) -> dict:
    value = graph.resolve_scope().settings["workspace"]
    for key in _PATHS[kind]:
        value = value[key]
    return thaw(value)


def _portable_request_options(value: dict) -> dict:
    parameters = value.get("parameters", {})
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
    options = {key: value[key] for key in ("endpoint", "custom_llm_provider", "api_mode")}
    if "request_options" in value:
        options["request_options"] = _portable_request_options(value["request_options"])
    return options


def _portable_plan(value: dict) -> dict:
    def member(item: dict) -> dict:
        result = {key: item[key] for key in ("provider_id", "model_id")}
        if "request_options" in item:
            result["request_options"] = _portable_request_options(item["request_options"])
        return result

    return {"name": value["name"], "primary": member(value["primary"]),
            "fallbacks": [member(item) for item in value.get("fallbacks", [])]}


def _portable_agent(value: dict, label: str) -> dict:
    instructions = value["instructions"]
    if instructions.get("system_prompt_file") or instructions.get("runtime_identity", {}).get("description_file"):
        raise ValueError(f"Agent {label} 引用了提示词文件，请在目标手动配置该 Agent")
    if any("factory" in item or item.get("options") for item in value.get("tools", {}).get("custom", [])):
        raise ValueError(f"Agent {label} 使用了自定义工具配置，请在目标手动配置该 Agent")
    return value


def _reject_private_references(value: object) -> None:
    if isinstance(value, dict):
        for item in value.values():
            _reject_private_references(item)
    elif isinstance(value, list):
        for item in value:
            _reject_private_references(item)
    elif isinstance(value, str) and _PRIVATE_REFERENCE.search(value):
        raise ValueError("选中的定义包含环境变量或秘密引用，请在目标手动配置该项")


def export_definition_sync(
    graph: ConfigGraph, kind: ConfigDefinitionKind, selections: list[str],
) -> tuple[dict[str, str], dict[str, object]]:
    entries = _directory(graph, kind)
    labels = {}
    requested = set(selections)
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
                "options": _portable_options(thaw(graph.resolve_provider(identity).settings["model_options"]), identity),
                "include_provider": identity in requested,
                "models": {key: {
                    **{field: model[field] for field in ("name", "model") if field in model},
                    "options": _portable_options(
                        thaw(graph.resolve_model(identity, key).settings["model_options"]), f"{identity}/{key}"),
                } for key, model in chosen.items()},
            }
        elif identity in requested:
            definitions[identity] = _portable_plan(entry) if kind == "model_plans" else _portable_agent(entry, identity)
    if requested.difference(labels):
        raise ValueError("选中的配置定义已不存在，请重新选择")
    _reject_private_references(definitions)
    return labels if not selections else {}, definitions


def plan_definition_sync(
    graph: ConfigGraph, kind: ConfigDefinitionKind, definitions: dict[str, dict[str, Any]], jsonc: str,
) -> ConfigDefinitionSyncPreviewDTO:
    current = _directory(graph, kind)
    draft = ConfigDefinitionSyncPreviewDTO(jsonc=jsonc, additions=[], updates=[], credentials_missing=[])
    path = ["settings", "workspace", *_PATHS[kind]]
    _reject_private_references(definitions)

    def edit(destination: list[str], value: object) -> None:
        draft.jsonc = set_source_value(draft.jsonc, tuple(destination), value)

    def record(identity: str, exists: bool) -> None:
        (draft.updates if exists else draft.additions).append(identity)

    def profile(identity: str, options: dict, previous: ResolvedNode | None, parent: str | None = None) -> str:
        if previous is not None:
            old = thaw(previous.settings["model_options"])
            if any(options[key] != old.get(key) for key in ("endpoint", "custom_llm_provider")):
                raise ValueError(f"{identity} 的目标服务地址或适配器不同，请使用不同 ID 或在目标手动更改连接")
            parent = parent or graph.node_reference(previous)
            if not parent.startswith("context:provider/") and options == _portable_options(old, identity):
                return parent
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
        if kind == "agents":
            edit(destination, _portable_agent(entry, identity))
            record(identity, identity in current)
            continue
        if kind == "model_plans":
            edit(destination, _portable_plan(entry))
            record(identity, identity in current)
            continue

        existing = current.get(identity)
        provider_node = graph.resolve_provider(identity) if existing is not None else None
        provider_options = _portable_options(entry["options"], identity)
        replace_provider = existing is None or entry["include_provider"] is True
        if replace_provider:
            provider_ref = profile(identity, provider_options, provider_node)
            if existing is None:
                edit(destination, {"name": entry["name"], "config_ref": provider_ref, "models": {}})
            else:
                edit([*destination, "name"], entry["name"])
                edit([*destination, "config_ref"], provider_ref)
            record(identity, existing is not None)
            if not _has_credentials(provider_node):
                draft.credentials_missing.append(identity)

        models = existing["models"] if existing is not None else {}
        target_provider = provider_options if replace_provider else thaw(provider_node.settings["model_options"])
        for model_id, model in entry["models"].items():
            if not _ID.fullmatch(model_id):
                raise ValueError("选中的模型 ID 无效")
            model_identity = f"{identity}/{model_id}"
            model_node = graph.resolve_model(identity, model_id) if model_id in models else None
            model_options = _portable_options(model["options"], model_identity)
            context = f"context:provider/{identity}"
            inherits_provider = (model_node is None and all(model_options[key] == target_provider.get(key)
                                                           for key in ("endpoint", "custom_llm_provider"))
                                 or model_id in models and models[model_id]["config_ref"] == context)
            if inherits_provider and model_options == _portable_options(target_provider, identity):
                reference = context
            else:
                reference = profile(model_identity, model_options, model_node, context if inherits_provider else None)
            item = {key: model[key] for key in ("name", "model") if key in model}
            edit([*destination, "models", model_id], {**item, "config_ref": reference})
            record(model_identity, model_id in models)
            credential_node = model_node or (provider_node if inherits_provider else None)
            if not _has_credentials(credential_node):
                draft.credentials_missing.append(model_identity)
    return draft


def _has_credentials(node: ResolvedNode | None) -> bool:
    options = node.settings.get("model_options", {}) if node is not None else {}
    return bool(options.get("api_key") or options.get("auth"))
