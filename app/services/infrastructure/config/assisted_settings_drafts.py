"""单个 Thread 运行时持有的有界设置草稿。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from app.core.config_sources import config_revision


@dataclass
class SettingsDraft:
    draft_id: str
    owner: tuple[str, str, str, str, str]
    baseline: str
    revision: int
    change: dict
    missing: list[str] = field(default_factory=list)

    def check_references(self, llm: dict) -> None:
        """只检查具名依赖是否齐全，最终生效关系由来源预检裁决。"""
        providers = llm["providers"]
        new_providers = self.change.get("providers", {})
        models = {(row.get("provider_id"), row.get("model_id")) for row in self.change.get("models", [])}
        missing = {f"provider/{provider}" for provider, _ in models
                   if provider and provider not in providers and provider not in new_providers}
        plans = self.change.get("model_plans", {})
        for plan in plans.values():
            for ref in [plan.get("primary"), *plan.get("fallbacks", [])]:
                if not ref or not {"provider_id", "model_id"} <= ref.keys():
                    continue
                provider, model = ref["provider_id"], ref["model_id"]
                if (provider, model) not in models and model not in providers.get(provider, {}).get("models", {}):
                    missing.add(f"model/{provider}/{model}")
        references = [self.change]
        for agent in self.change.get("agents", {}).values():
            references.extend([agent, *agent.get("tasks", {}).values()])
        for ref in references:
            if (plan_id := ref.get("model_plan_id")) and plan_id not in llm["model_plans"] and plan_id not in plans:
                missing.add(f"model_plan/{plan_id}")
        self.missing = sorted(missing)

    @property
    def size_bytes(self) -> int:
        return len(json.dumps(self.change, ensure_ascii=False, separators=(",", ":")).encode())

    def fields(self) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []

        def visit(value: object, path: tuple[str, ...]) -> None:
            if path == ("models",) and isinstance(value, list):
                for item in value:
                    identity = f"{item['provider_id']}/{item['model_id']}"
                    result.append({"path": f"models/{identity}/model", "value": item})
                return
            if len(path) == 3 and path[0] == "model_plans" and path[-1] == "fallbacks" and isinstance(value, list):
                for item in value:
                    identity = f"{item['provider_id']}/{item['model_id']}"
                    result.append({"path": f"{'/'.join(path)}/{identity}/reference", "value": item})
                return
            if isinstance(value, dict):
                for key, child in value.items():
                    visit(child, (*path, str(key)))
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    visit(child, (*path, str(index)))
            else:
                shown: object = value
                if path and path[-1] == "system_prompt" and isinstance(value, str):
                    shown = {"length": len(value), "digest": config_revision({"text": value})}
                result.append({"path": "/".join(path), "value": shown})

        visit(self.change, ())
        return result


def merge_settings_change(current: dict, patch: dict) -> dict:
    """按设置对象稳定身份合并分批变更。"""
    result = dict(current)
    keyed_lists = {"models": ("provider_id", "model_id")}
    keyed_maps = {"providers", "model_plans", "agents"}
    for key, value in patch.items():
        if key in keyed_lists:
            by_identity = {
                (item["provider_id"], item["model_id"]): item
                for item in result.get(key, [])
            }
            for item in value:
                identity = tuple(item[field] for field in keyed_lists[key])
                by_identity[identity] = {**by_identity.get(identity, {}), **item}
            result[key] = list(by_identity.values())
        elif key in keyed_maps:
            merged = dict(result.get(key, {}))
            for identity, item in value.items():
                prior = merged.get(identity, {})
                merged[identity] = {**prior, **item}
                if key == "agents" and "tasks" in item:
                    merged[identity]["tasks"] = {
                        **prior.get("tasks", {}),
                        **{name: {**prior.get("tasks", {}).get(name, {}), **patch}
                           for name, patch in item["tasks"].items()},
                    }
            result[key] = merged
        elif key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = {**result[key], **value}
        else:
            result[key] = value
    return result


def remove_settings_field(change: dict, path: str) -> dict:
    parts = path.split("/")
    if not path or any(not part for part in parts):
        raise ValueError("撤销字段需要完整的字段路径")
    result = json.loads(json.dumps(change))
    if len(parts) == 4 and parts[0] == "models" and parts[3] == "model":
        models = result.get("models", [])
        remaining = [item for item in models
                     if (item["provider_id"], item["model_id"]) != (parts[1], parts[2])]
        if len(remaining) == len(models):
            raise ValueError("草稿字段不存在")
        result["models"] = remaining
        return result
    if len(parts) == 6 and parts[0] == "model_plans" and parts[2] == "fallbacks" and parts[5] == "reference":
        fallbacks = result.get("model_plans", {}).get(parts[1], {}).get("fallbacks")
        if not isinstance(fallbacks, list):
            raise ValueError("草稿字段不存在")
        remaining = [item for item in fallbacks
                     if (item["provider_id"], item["model_id"]) != (parts[3], parts[4])]
        if len(remaining) == len(fallbacks):
            raise ValueError("草稿字段不存在")
        result["model_plans"][parts[1]]["fallbacks"] = remaining
        return result
    node: object = result
    for part in parts[:-1]:
        if isinstance(node, list):
            if not part.isdecimal() or int(part) >= len(node):
                raise ValueError("草稿字段不存在")
            node = node[int(part)]
        elif isinstance(node, dict) and part in node:
            node = node[part]
        else:
            raise ValueError("草稿字段不存在")
    leaf = parts[-1]
    if isinstance(node, list):
        if not leaf.isdecimal() or int(leaf) >= len(node):
            raise ValueError("草稿字段不存在")
        del node[int(leaf)]
    elif isinstance(node, dict) and leaf in node:
        del node[leaf]
    else:
        raise ValueError("草稿字段不存在")
    return result
