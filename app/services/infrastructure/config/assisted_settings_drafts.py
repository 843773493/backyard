"""单个 Thread 运行时持有的有界同源草稿。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from app.services.infrastructure.config.setting_fields import parts, public_value


@dataclass
class SettingsDraft:
    draft_id: str
    owner: tuple[str, ...]
    baseline: str
    revision: int
    change: dict
    missing: list[str] = field(default_factory=list)

    def check_references(self, llm: dict) -> None:
        """只提示本次涉及的未齐引用。最终判定交给实际配置预检。"""
        changes = {parts(key): value for key, value in self.change.get("fields", {}).items()}
        providers = llm["providers"]
        models = {(p[2], p[4]) for p in changes if len(p) >= 5 and p[:2] == ("llm", "providers") and p[3] == "models"}
        plans = {p[2] for p in changes if len(p) >= 3 and p[:2] == ("llm", "model_plans")}
        missing = set()
        for path, value in changes.items():
            if path[-1] == "model_plan_id" and isinstance(value, str) and value not in llm["model_plans"] and value not in plans:
                missing.add(f"model_plan/{value}")
            if path[:2] != ("llm", "model_plans"):
                continue
            for ref in value if isinstance(value, list) else [value]:
                if isinstance(ref, dict) and {"provider_id", "model_id"} <= ref.keys():
                    provider, model = ref["provider_id"], ref["model_id"]
                    if (provider, model) not in models and model not in providers.get(provider, {}).get("models", {}):
                        missing.add(f"model/{provider}/{model}")
        self.missing = sorted(missing)

    @property
    def size_bytes(self) -> int:
        return len(json.dumps(self.change, ensure_ascii=False, separators=(",", ":")).encode())

    def fields(self) -> list[dict[str, object]]:
        return [{"path": key, "value": public_value(parts(key), value)}
                for key, value in self.change.get("fields", {}).items()] + [
            {"path": key, "remove": True} for key in self.change.get("remove", [])
        ]


def merge_settings_change(current: dict, patch: dict) -> dict:
    fields = {**current.get("fields", {}), **patch.get("fields", {})}
    remove = dict.fromkeys([*current.get("remove", ()), *patch.get("remove", ())])
    for key in patch.get("fields", {}):
        remove.pop(key, None)
    for key in patch.get("remove", ()):
        fields.pop(key, None)
    return {"fields": fields, "remove": list(remove)}


def remove_settings_field(change: dict, path: str) -> dict:
    result = merge_settings_change(change, {})
    if path in result["fields"]:
        del result["fields"][path]
    elif path in result["remove"]:
        result["remove"].remove(path)
    else:
        raise ValueError("草稿字段不存在")
    return result
