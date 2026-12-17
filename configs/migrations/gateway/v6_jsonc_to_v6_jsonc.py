"""退休 0.0.76 Gateway v6 中由 Workspace 接管的默认配置。"""

from collections.abc import Iterator
from copy import deepcopy

_HISTORY_DEFAULT = {"loading": {"progressive": {
    "initial": {"turns": 5, "include": ["user", "metadata", "thinking", "tool_summary", "final_response", "internal"]},
    "anchor": {"before_turns": 3, "after_turns": 3, "include": ["user", "metadata", "final_response", "internal"]},
}}}
_SKILL_DEFAULT = ["gateway-context", "web-search-fetch", "skill-creator"]
# 0.0.76 可继续使用 0.0.65 发行版冻结的 inline（756ed78f2）。
_FROZEN_0_0_65_SKILL_DEFAULT = ["gateway-context", "web-search-fetch"]
RETIRED_GATEWAY_V6_PATHS = (
    "/features/session_history",
    "/runtime/workspace/default_skill_groups",
)


def _retired_value_is_default(value: object, default: object) -> bool:
    if isinstance(value, dict) and isinstance(default, dict):
        # 覆盖层可只声明默认值的一部分。
        return all(key in default and _retired_value_is_default(item, default[key]) for key, item in value.items())
    return type(value) is type(default) and value == default


def _retire(gateway: dict, *, source: str, skill_default: list[str], transfer_legacy_skills: bool) -> None:
    for path, default in zip(RETIRED_GATEWAY_V6_PATHS, (_HISTORY_DEFAULT, skill_default), strict=True):
        *parents, key = path.strip("/").split("/")
        branches = []
        container = gateway
        for part in parents:
            child = container.get(part)
            if not isinstance(child, dict):
                break
            branches.append((container, part))
            container = child
        else:
            if key not in container:
                continue
            transferred = (key == "default_skill_groups" and transfer_legacy_skills
                           and container[key] == _FROZEN_0_0_65_SKILL_DEFAULT)
            if not transferred and not _retired_value_is_default(container[key], default):
                raise ValueError(f"旧 Gateway 配置包含自定义值，需要用户决定，保留原件: {source}{path}")
            del container[key]
            for parent, part in reversed(branches):
                if parent[part]:
                    break
                del parent[part]


def _gateway_nodes(payload: dict) -> Iterator[dict]:
    profiles = payload.get("profiles", {})
    for node in (payload, *(profiles.values() if isinstance(profiles, dict) else ())):
        settings = node.get("settings") if isinstance(node, dict) else None
        gateway = settings.get("gateway") if isinstance(settings, dict) else None
        if isinstance(gateway, dict):
            yield gateway


def _skill_groups(gateway: dict) -> tuple[bool, object]:
    runtime = gateway.get("runtime")
    workspace = runtime.get("workspace") if isinstance(runtime, dict) else None
    if isinstance(workspace, dict) and "default_skill_groups" in workspace:
        return True, workspace["default_skill_groups"]
    return False, None


def has_retired_gateway_v6_fields(payload: dict, *, document: bool) -> bool:
    for gateway in _gateway_nodes(payload) if document else (payload,):
        features, runtime = gateway.get("features"), gateway.get("runtime")
        workspace = runtime.get("workspace") if isinstance(runtime, dict) else None
        if (isinstance(features, dict) and "session_history" in features
                or isinstance(workspace, dict) and "default_skill_groups" in workspace):
            return True
    return False


def migrate_v6_jsonc_to_v6_jsonc(
    payload: dict, *, source: str, skill_default: list[str] = _SKILL_DEFAULT,
    transfer_legacy_skills: bool = False,
) -> dict:
    if not has_retired_gateway_v6_fields(payload, document=True):
        return payload
    result = deepcopy(payload)
    for gateway in _gateway_nodes(result):
        _retire(gateway, source=source, skill_default=skill_default, transfer_legacy_skills=transfer_legacy_skills)
    return result


def retire_default_values(
    payload: dict, *, source: str, skill_default: list[str] = _SKILL_DEFAULT,
    transfer_legacy_skills: bool = False,
) -> dict:
    result = deepcopy(payload)
    _retire(result, source=source, skill_default=skill_default, transfer_legacy_skills=transfer_legacy_skills)
    return result
