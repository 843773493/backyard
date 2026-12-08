"""原生发行清单选择内置插件版本；配置保存选择，传输只使用精确版本。"""

from __future__ import annotations

import os
from collections.abc import Mapping
from functools import lru_cache

from app.core.distribution_identity import MANIFEST_ENV, load_bundled_plugin_versions

BUNDLED_PLUGIN_VERSION = "@bundled"


@lru_cache(maxsize=1)
def _current_versions(manifest_path: str) -> dict[str, str]:
    # Launcher 在一代服务存活期间固定清单；同一代的调用必须选择同一制品。
    return load_bundled_plugin_versions(manifest_path)


def resolve_plugin_version(entry: Mapping[str, object]) -> Mapping[str, object]:
    if entry.get("package_version") != BUNDLED_PLUGIN_VERSION:
        return entry
    package_id = str(entry["package_id"])
    if entry.get("pinned"):
        raise ValueError(f"固定插件必须填写确切包版本: {package_id}/{entry['plugin_id']}")
    manifest_path = os.environ.get(MANIFEST_ENV)
    version = _current_versions(manifest_path).get(package_id) if manifest_path else None
    if version is None:
        raise ValueError(f"当前发行清单未提供内置插件: {package_id}/{entry['plugin_id']}")
    return {**entry, "package_version": version}


def project_plugin_versions(config: dict[str, object], *sections: str) -> dict[str, object]:
    """显示已选制品但不回写原 JSONC，也不改变发布快照的原始定义。"""
    plugins = config.get("plugins")
    if not isinstance(plugins, dict):
        return config
    return {**config, "plugins": {**plugins, **{
        section: {**group, "entries": [resolve_plugin_version(entry) for entry in group["entries"]]}
        for section in sections if (group := plugins.get(section)) and group.get("entries")
    }}}
