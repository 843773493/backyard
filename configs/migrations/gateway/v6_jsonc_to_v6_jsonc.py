"""退休 Gateway v6 中由新 owner 接管的配置。"""

from collections.abc import Iterator
from copy import deepcopy

from app.gateway.federation.ports import principal_ref_for_gateway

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

_DIRECT_CAPABILITIES = frozenset({
    "discovery", "send", "read", "wait", "reply", "fork_source", "fork_target", "file_write",
    "thread_activity", "thread_start_or_steer_turn", "managed_workspace_admin",
    "configuration_read", "configuration_write", "service_plugin_installation_manage",
    "service_plugin_runtime_manage",
})


def _legacy_federation(gateway: dict) -> dict | None:
    permissions = gateway.get("permissions")
    policy = permissions.get("federation") if isinstance(permissions, dict) else None
    if isinstance(policy, dict) and (
        "default_effect" in policy or "hardening_enabled" in policy or (
            isinstance(rules := policy.get("rules"), list)
            and any(isinstance(rule, dict) and rule.get("capability") != "transit" for rule in rules)
        )
    ):
        return policy
    return None


def has_legacy_federation(payload: dict, *, document: bool) -> bool:
    return any(_legacy_federation(gateway) is not None for gateway in (
        _gateway_nodes(payload) if document else (payload,)
    ))


def _retire_federation(gateway: dict, *, source: str, ssh_peers: frozenset[str]) -> None:
    # TODO: 1.0.21（3a05ea393）移出发布支持窗口后，复核并删除此同版转换。
    policy = _legacy_federation(gateway)
    if policy is None:
        return
    location = f"{source}/permissions/federation"
    if policy.get("default_effect", "allow") != "allow" or policy.get("hardening_enabled", False) is not False:
        raise ValueError(f"旧联邦默认策略存在自定义限制，需要用户决定，保留原件: {location}")
    if "rules" in policy:
        rules = policy["rules"]
        if not isinstance(rules, list):
            raise ValueError(f"旧联邦规则格式未知，需要用户决定，保留原件: {location}/rules")
        transit = []
        for index, rule in enumerate(rules):
            if isinstance(rule, dict):
                capability = rule.get("capability")
                if capability == "transit":
                    transit.append(rule)
                    continue
                peer = rule.get("origin_gateway_id")
                if (isinstance(capability, str) and capability in _DIRECT_CAPABILITIES
                        and rule.get("effect") == "allow" and isinstance(peer, str) and peer in ssh_peers
                        and rule.get("principal_ref") == principal_ref_for_gateway(peer)
                        and rule.keys() <= {"capability", "effect", "origin_gateway_id", "principal_ref"}):
                    continue
            raise ValueError(f"旧联邦直连规则无法由 SSH 授权接管，需要用户决定，保留原件: {location}/rules/{index}")
        # 数组整体覆盖父节点，空数组也需要保留。
        policy["rules"] = transit
    policy.pop("default_effect", None)
    policy.pop("hardening_enabled", None)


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
                or isinstance(workspace, dict) and "default_skill_groups" in workspace
                or _legacy_federation(gateway) is not None):
            return True
    return False


def migrate_v6_jsonc_to_v6_jsonc(
    payload: dict, *, source: str, skill_default: list[str] = _SKILL_DEFAULT,
    transfer_legacy_skills: bool = False, ssh_peers: frozenset[str] = frozenset(),
) -> dict:
    if not has_retired_gateway_v6_fields(payload, document=True):
        return payload
    result = deepcopy(payload)
    for gateway in _gateway_nodes(result):
        _retire(gateway, source=source, skill_default=skill_default, transfer_legacy_skills=transfer_legacy_skills)
        _retire_federation(gateway, source=source, ssh_peers=ssh_peers)
    return result


def retire_default_values(
    payload: dict, *, source: str, skill_default: list[str] = _SKILL_DEFAULT,
    transfer_legacy_skills: bool = False, ssh_peers: frozenset[str] = frozenset(),
) -> dict:
    result = deepcopy(payload)
    _retire(result, source=source, skill_default=skill_default, transfer_legacy_skills=transfer_legacy_skills)
    _retire_federation(result, source=source, ssh_peers=ssh_peers)
    return result


def plugin_reference_locations(value: object, kind: str, pointer: str = "") -> Iterator[tuple[str, dict]]:
    """按参数树的实际 JSON Pointer 定位指定类型的私有引用。"""
    if isinstance(value, dict):
        if value.get("kind") == kind:
            yield pointer, value
        else:
            for key, child in value.items():
                yield from plugin_reference_locations(child, kind, pointer + "/" + key.replace("~", "~0").replace("/", "~1"))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from plugin_reference_locations(child, kind, f"{pointer}/{index}")
