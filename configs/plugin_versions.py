"""原生发行清单选择内置插件版本；配置保存选择，传输只使用精确版本。"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from functools import lru_cache

from app.core.distribution_identity import MANIFEST_ENV, load_bundled_plugin_versions

BUNDLED_PLUGIN_VERSION = "@bundled"
TEAM_PLUGIN_PACKAGE = "backyard.team"
TEAM_PLUGIN_ID = "team"


def is_workspace_host_plugin(package_id: str, plugin_id: str) -> bool:
    return (package_id, plugin_id) == (TEAM_PLUGIN_PACKAGE, TEAM_PLUGIN_ID)


def workspace_host_binding(entry: Mapping[str, object]) -> bool:
    return is_workspace_host_plugin(str(entry["package_id"]), str(entry["plugin_id"]))


def require_workspace_host_selection(entry: Mapping[str, object]) -> None:
    if entry.get("pinned") or entry.get("package_version") != BUNDLED_PLUGIN_VERSION:
        raise ValueError("团队插件跟随应用发行，绑定版本必须是 @bundled 且不能固定")


def bundled_team_default() -> dict[str, object] | None:
    if _bundled_version(TEAM_PLUGIN_PACKAGE) is None:
        return None
    return {
        "package_id": TEAM_PLUGIN_PACKAGE,
        "plugin_id": TEAM_PLUGIN_ID,
        "package_version": BUNDLED_PLUGIN_VERSION,
        "enabled": True,
    }


def with_workspace_bundled_defaults(entries: Sequence[object]) -> Sequence[object]:
    default = bundled_team_default()
    if default is not None and not any(isinstance(entry, Mapping) and workspace_host_binding(entry) for entry in entries):
        return (*entries, default)
    return entries


@lru_cache(maxsize=1)
def _current_versions(manifest_path: str) -> dict[str, str]:
    # Launcher 在一代服务存活期间固定清单；同一代的调用必须选择同一制品。
    return load_bundled_plugin_versions(manifest_path)


def _bundled_version(package_id: str) -> str | None:
    """当前发行清单声明的内置版本；未注入清单或未声明该包时为 None。"""
    manifest_path = os.environ.get(MANIFEST_ENV)
    return _current_versions(manifest_path).get(package_id) if manifest_path else None


def follows_bundled(entry: Mapping[str, object]) -> bool:
    """绑定是否跟随当前发行清单：未固定，且该包由清单声明为内置。"""
    return not entry.get("pinned") and _bundled_version(str(entry["package_id"])) is not None


def resolve_plugin_version(entry: Mapping[str, object]) -> Mapping[str, object]:
    """解析绑定版本：未固定的内置插件绑定跟随当前发行清单。

    固定只能由 `pinned` 显式表达；`@bundled` 是显式跟随写法，与未固定的确切版本
    等价。清单未声明该包的确切绑定保持原版本，不猜测库存替代版本。
    """
    package_id = str(entry["package_id"])
    follow = entry.get("package_version") == BUNDLED_PLUGIN_VERSION
    if entry.get("pinned"):
        if follow:
            raise ValueError(f"固定插件必须填写确切包版本: {package_id}/{entry['plugin_id']}")
        return entry
    version = _bundled_version(package_id)
    if version is None:
        if follow:
            raise ValueError(f"当前发行清单未提供内置插件: {package_id}/{entry['plugin_id']}")
        return entry
    if not follow and entry.get("package_version") == version:
        return entry
    return {**entry, "package_version": version}


def project_plugin_versions(config: dict[str, object], *sections: str) -> dict[str, object]:
    """显示已选制品但不回写原 JSONC，也不改变发布快照的原始定义。"""
    plugins = config.get("plugins")
    if not isinstance(plugins, dict):
        return config
    result = {**plugins}
    for section in sections:
        group = plugins.get(section)
        if group is None:
            continue
        entries = group.get("entries", [])
        if section == "workspace_defaults":
            entries = with_workspace_bundled_defaults(entries)
        result[section] = {**group, "entries": [resolve_plugin_version(entry) for entry in entries]}
    return {**config, "plugins": result}
