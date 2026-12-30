"""Workspace 配置中的服务插件绑定解析。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from app.core.path_utils import get_backyard_home
from app.core.workspace_identity import read_workspace_id, workspace_identity_path
from app.schemas.gateway.service_plugin import PluginBinding
from configs.plugin_versions import (
    bundled_team_default,
    is_workspace_host_plugin,
    project_plugin_versions,
    require_workspace_host_selection,
    resolve_plugin_version,
    with_workspace_bundled_defaults,
    workspace_host_binding,
)
from configs.runtime import require_no_legacy_workspace_team


def workspace_host_binding_for(bindings: Sequence[PluginBinding]) -> PluginBinding | None:
    return next((binding for binding in bindings
                 if is_workspace_host_plugin(binding.package_id, binding.plugin_id)), None)


def gateway_workspace_bindings(bindings: Sequence[PluginBinding]) -> list[PluginBinding]:
    return [binding for binding in bindings
            if not is_workspace_host_plugin(binding.package_id, binding.plugin_id)]


_PLUGIN_RESOURCE_KINDS = {"terminal": "terminal", "browser": "browser_context", "debugging": "node_debug_process"}


def plugin_resource_kinds_for_usage(kinds: frozenset[str]) -> frozenset[str]:
    """只将工作区插件能持有的外部资源类型交给运行时驻留状态。"""
    return kinds.intersection(_PLUGIN_RESOURCE_KINDS.values())


def resource_plugin_bindings(
    bindings: Sequence[PluginBinding], kinds: frozenset[str], mcp_dependencies: Sequence[PluginBinding],
) -> list[PluginBinding]:
    """匹配工作区已持有的外部资源及 MCP 配置中的运行依赖。"""
    return [
        binding for binding in bindings
        if binding.enabled and (
            binding in mcp_dependencies or (
                binding.package_id == "backyard.developer-tools" and _PLUGIN_RESOURCE_KINDS.get(binding.plugin_id) in kinds
            )
        )
    ]


def verified_workspace_plugin_entrypoint(binding: PluginBinding) -> Path:
    from app.gateway.plugins.packages import PluginPackageStore

    return PluginPackageStore(get_backyard_home() / "plugins/packages").workspace_entrypoint(
        binding.package_id, binding.package_version, binding.plugin_id,
    )


def workspace_plugin_entries(config: Mapping[str, object]) -> Sequence[object]:
    require_no_legacy_workspace_team(config)
    plugins = config.get("plugins", {})
    if not isinstance(plugins, Mapping):
        raise TypeError("plugins 必须是对象")
    runtime = plugins.get("runtime", {})
    if not isinstance(runtime, Mapping):
        raise TypeError("plugins.runtime 必须是对象")
    entries = runtime.get("entries", [])
    if not isinstance(entries, (list, tuple)):
        raise TypeError("plugins.runtime.entries 必须是数组")

    return entries


def project_workspace_plugin_versions(config: dict[str, object]) -> dict[str, object]:
    plugins = config.get("plugins", {})
    assert isinstance(plugins, Mapping)
    runtime = plugins.get("runtime", {})
    assert isinstance(runtime, Mapping)
    entries = with_workspace_bundled_defaults(workspace_plugin_entries(config))
    return project_plugin_versions({
        **config, "plugins": {**plugins, "runtime": {**runtime, "entries": list(entries)}},
    }, "runtime")


def workspace_plugin_bindings(
    config: Mapping[str, object], *, workspace_id: str | None,
) -> list[PluginBinding]:
    entries = workspace_plugin_entries(config)
    if entries and not workspace_id:
        raise ValueError("配置 Workspace 插件绑定时必须有真实 workspace_id")
    if workspace_id is not None:
        entries = with_workspace_bundled_defaults(entries)

    bindings: list[PluginBinding] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise TypeError("Workspace 插件绑定条目必须是对象")
        if "workspace_id" in entry:
            raise ValueError("Workspace 插件绑定不得自行填写 workspace_id")
        if workspace_host_binding(entry):
            require_workspace_host_selection(entry)
        binding = PluginBinding.model_validate({**resolve_plugin_version(entry), "workspace_id": workspace_id})
        key = (binding.package_id, binding.plugin_id)
        if key in seen:
            raise ValueError("同一 Workspace 插件绑定不得重复")
        seen.add(key)
        bindings.append(binding)
    return bindings


def workspace_plugin_bindings_for_root(
    config: Mapping[str, object], *, workspace_root: Path | None,
) -> list[PluginBinding]:
    entries = workspace_plugin_entries(config)
    workspace_id = (
        read_workspace_id(workspace_root)
        if workspace_root is not None and (
            entries or bundled_team_default() is not None and workspace_identity_path(workspace_root).is_file()
        )
        else None
    )
    return workspace_plugin_bindings(config, workspace_id=workspace_id)
