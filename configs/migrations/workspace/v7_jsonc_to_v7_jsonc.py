"""Workspace v7 的离线配置维护。"""

from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from urllib.parse import unquote

from configs.runtime import merge_json_objects, workspace_config_nodes


def legacy_team_nodes(payload: dict) -> Iterator[dict]:
    for node in workspace_config_nodes(payload):
        if isinstance(runtime := node.get("runtime"), dict) and "team" in runtime:
            yield runtime


def without_legacy_team(payload: dict, *, source: str) -> dict:
    # TODO：Workspace v7 旧团队开关不再属于支持来源后，移除这项离线清理。
    if next(legacy_team_nodes(payload), None) is None:
        return payload
    result = deepcopy(payload)
    for runtime in legacy_team_nodes(result):
        team = runtime["team"]
        if payload.get("config_version") != 7 or (
            not isinstance(team, dict) or set(team) != {"enabled"} or not isinstance(team["enabled"], bool)
        ):
            raise ValueError(f"Workspace runtime.team 来源版本或结构未识别，保留原件: {source}")
        del runtime["team"]
    return result


def retain_removed_inline_models(
    document: dict, *, retired: dict, inherited: dict[str, set[str]], schema: dict,
    inline_uri: str, live_profiles: set[str],
) -> dict:
    """保留本层实际覆盖或引用的定义，用户字段继续覆盖原默认值。"""
    workspace = document["settings"].get("workspace", {})
    llm = workspace.get("llm", {})
    plans = llm.get("model_plans", {})
    providers = llm.get("providers", {})
    selected_plans = set(plans)
    for agent in workspace.get("agents", {}).values():
        selected_plans.add(agent.get("model_plan_id"))
        tasks = agent.get("derived_tasks", {})
        naming = tasks.get("session_naming", {})
        selected_plans.update(option.get("model_plan_id") for option in (
            naming.get("suggestion", {}), naming.get("automatic", {}),
            tasks.get("context_compaction", {}).get("idle", {}), tasks.get("composer_predictions", {}),
        ))

    added_plans = {
        key: merge_json_objects(retired["model_plans"][key], plans.get(key, {}),
                                schema={"$ref": "#/$defs/modelPlan", "$defs": schema["$defs"]})
        for key in (retired["model_plans"].keys() & selected_plans) - inherited["model_plans"]
    }
    selected_providers = set(providers)
    for plan in {**plans, **added_plans}.values():
        selected_providers.update(
            member.get("provider_id") for member in (plan.get("primary", {}), *plan.get("fallbacks", ()))
        )
    added_providers = {
        key: merge_json_objects(retired["providers"][key], providers.get(key, {}))
        for key in (retired["providers"].keys() & selected_providers) - inherited["providers"]
    }
    result = deepcopy(document)
    if added_plans or added_providers:
        destination = result["settings"].setdefault("workspace", {}).setdefault("llm", {})
        for key, additions in (("model_plans", added_plans), ("providers", added_providers)):
            if additions:
                destination.setdefault(key, {}).update(additions)

    def profile_name(pointer: str) -> str:
        return pointer.removeprefix("/profiles/").replace("~1", "/").replace("~0", "~")

    def copy_profile(name: str) -> None:
        profile = retired["profiles"][name]
        profiles = result.setdefault("profiles", {})
        if name in profiles and profiles[name] != profile:
            raise ValueError(f"旧内置模型 profile 与同名用户定义冲突，保留原件: {name}")
        profiles[name] = deepcopy(profile)

    for key in added_providers:
        old = retired["providers"][key]
        overrides = providers.get(key, {})
        refs = [old["config_ref"]] if "config_ref" not in overrides else []
        local_models = overrides.get("models", {})
        refs.extend(
            model["config_ref"] for name, model in old["models"].items()
            if "config_ref" not in local_models.get(name, {})
        )
        for ref in refs:
            if ref.startswith("#/profiles/"):
                copy_profile(profile_name(unquote(ref[1:])))

    # 用户私有 profile 可能只覆盖凭据，连接参数来自显式 builtin 父节点。
    references = [(profile, "extends") for profile in result.get("profiles", {}).values()]
    for provider in result["settings"].get("workspace", {}).get("llm", {}).get("providers", {}).values():
        references.extend((node, "config_ref") for node in (provider, *provider.get("models", {}).values()))
    for node, key in references:
        owner, _, fragment = node.get(key, "").partition("#")
        pointer = unquote(fragment)
        if owner in {"builtin:workspace", inline_uri} and pointer.startswith("/profiles/"):
            name = profile_name(pointer)
            if name not in live_profiles and name in retired["profiles"]:
                copy_profile(name)
                node[key] = "#" + fragment
    return result


def bind_private_headers(node: dict, *, gateway_id: str, workspace_root: Path) -> list[tuple[dict, dict]]:
    """1.0.23 的 Header 引用已有精确目标，只缺所属 Gateway。"""
    from app.services.infrastructure.mcp.config import parse_mcp_server_configs

    changed = []
    for server_id, server in node.get("mcp", {}).get("servers", {}).items():
        before = len(changed)
        for reference in server.get("headers", {}).values():
            if isinstance(reference, dict) and reference.get("kind") == "mcp_private_header" and "gateway_id" not in reference:
                changed.append((reference.copy(), reference))
                reference["gateway_id"] = gateway_id
        if len(changed) != before:
            parse_mcp_server_configs({"servers": {server_id: server}}, workspace_root=workspace_root)
    return changed
