"""内置制品的保留策略；引用与删除复用逐版本卸载的原生临界区。"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable

import httpx
from portalocker.exceptions import LockException

from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.config import GatewayConfigReloadService
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.plugins.packages import InstalledPluginPackage
from app.gateway.plugins.workspaces import WorkspacePluginBindings
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.runtime.service_plugins.runtime import (
    GatewayPluginRuntime,
    gateway_plugin_bindings,
    workspace_default_bindings,
)
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.schemas.gateway.plugin_installation import (
    PluginCleanupEntry,
    PluginCleanupVersion,
)
from app.schemas.gateway.service_plugin_workspace import WorkspacePluginCreation

logger = logging.getLogger(__name__)
_CHECK_ERRORS = (ValueError, LookupError, RuntimeError, OSError, httpx.HTTPError, LockException)


def _key(package: InstalledPluginPackage) -> tuple[str, str]:
    return package.manifest.package_id, package.manifest.version


def _size(package: InstalledPluginPackage) -> int:
    return sum(item.stat().st_size for item in package.root.rglob("*") if item.is_file())


def _has_workspace_scope(package: InstalledPluginPackage) -> bool:
    return any(plugin.instance_scope == "workspace" for plugin in package.manifest.plugins)


class BundledPackageRetention:
    def __init__(
        self, current: dict[str, str], *,
        config_reload: GatewayConfigReloadService,
        registry: GatewayWorkspaceRegistry,
        state_store: GatewayStateStore,
        workspace_bindings: WorkspacePluginBindings,
        runtime: GatewayPluginRuntime,
        skill_sources: GatewaySkillSourceOwner,
    ) -> None:
        self._current = current
        self._gateway_config_reload = config_reload
        self._registry = registry
        self._gateway_state = state_store
        self._workspace_plugin_bindings = workspace_bindings
        self._service_plugins = runtime
        self._skill_source_owner = skill_sources

    def _configuration_references(self) -> dict[tuple[str, str], list[str]]:
        """调用方持配置和拓扑锁，读取当前 Gateway 配置引用。"""
        references: dict[tuple[str, str], list[str]] = defaultdict(list)
        payload = self._gateway_config_reload.config.payload
        for binding in gateway_plugin_bindings(payload):
            references[binding.package_id, binding.package_version].append(f"configuration:{binding.plugin_id}")
        for binding in workspace_default_bindings(payload):
            references[binding.package_id, binding.package_version].append(f"workspace-default:{binding.plugin_id}")
        for target in self._registry.targets():
            if target.plugin_creation is not None:
                creation = WorkspacePluginCreation.model_validate(target.plugin_creation)
                for binding in creation.bindings:
                    references[binding.package_id, binding.package_version].append(
                        f"workspace-create:{target.workspace_id}:{creation.intent_id}:{binding.plugin_id}")
        for pending in self._gateway_state.list_pending_config_candidates(config_domain="gateway"):
            for binding in [*gateway_plugin_bindings(pending.payload), *workspace_default_bindings(pending.payload)]:
                references[binding.package_id, binding.package_version].append(f"candidate:{pending.candidate_id}:{binding.plugin_id}")
        return references

    def _package_references(self, package: InstalledPluginPackage,
                           references: dict[tuple[str, str], list[str]]) -> list[str]:
        key = package.manifest.package_id, package.manifest.version
        return [*references.get(key, ()), *self._service_plugins.references(*key),
                *self._skill_source_owner.read_references(*key)]

    async def uninstall(self, package_id: str, version: str, *, authorize: Callable[[], None]) -> None:
        owner = self._service_plugins
        async with self._gateway_config_reload.mutation_guard(), self._registry.backend_topology_lock:
            authorize()
            package = await asyncio.to_thread(owner.packages.installed_metadata, package_id, version)
            references = self._configuration_references()
            if _has_workspace_scope(package):
                workspace_references = await self._workspace_plugin_bindings.read_references([
                    PluginCleanupVersion(package_id=package_id, package_version=version),
                ])
                for key, reasons in workspace_references.items():
                    references[key].extend(reasons)
            authorize()
            await run_sync_shielded(owner.packages.uninstall, package_id, version,
                references=self._package_references(package, references))
            owner.release_uninstalled(package_id, version)

    def bundled_state(self, package: InstalledPluginPackage) -> str | None:
        package_id, version = _key(package)
        if self._current.get(package_id) == version:
            return "current"
        return "historical" if package.bundled_at_ns is not None else None

    async def run_once(self) -> str:
        """执行一次清理；由统一维护调度决定何时触发，失败向上抛出等待显式重试。"""
        entries = await self.collect(automatic=True)
        removed = 0
        for entry in entries:
            if entry.state == "removed":
                removed += 1
                logger.info("已清理旧内置插件 %s@%s", entry.package_id, entry.package_version)
            elif self._reference_incomplete(entry):
                logger.warning("跳过内置插件清理 %s@%s: %s",
                               entry.package_id, entry.package_version, "; ".join(entry.reasons))
        return f"removed {removed} of {len(entries)}"

    @staticmethod
    def _reference_incomplete(entry: PluginCleanupEntry) -> bool:
        return any(reason.startswith(("references-unavailable:", "remove-failed:")) for reason in entry.reasons)

    async def collect(self, *, confirmed: list[PluginCleanupVersion] | None = None,
                      automatic: bool = False, authorize: Callable[[], None] | None = None) -> list[PluginCleanupEntry]:
        if not self._current:
            return []
        owner = self._service_plugins
        selected = None if confirmed is None else {(item.package_id, item.package_version) for item in confirmed}
        async with self._gateway_config_reload.mutation_guard(), self._registry.backend_topology_lock:
            if authorize:
                authorize()
            packages = [pkg for pkg in await asyncio.to_thread(owner.packages.inventory)
                        if pkg.manifest.package_id in self._current]
            installed = {_key(pkg) for pkg in packages}
            rollback: dict[str, InstalledPluginPackage] = {}
            protection: dict[tuple[str, str], list[str]] = {}
            for pkg in packages:
                package_id, version = _key(pkg)
                current = self._current[package_id]
                if current == version:
                    protection[_key(pkg)] = ["current"]
                elif pkg.bundled_at_ns is None:
                    protection[_key(pkg)] = ["unknown-origin"]
                elif (package_id, current) not in installed:
                    protection[_key(pkg)] = ["current-missing"]
                elif package_id not in rollback or pkg.bundled_at_ns > (rollback[package_id].bundled_at_ns or 0):
                    rollback[package_id] = pkg
            protection.update({_key(pkg): ["rollback"] for pkg in rollback.values()})
            candidates = [pkg for pkg in packages if _key(pkg) not in protection
                          and (selected is None or _key(pkg) in selected)]
            if automatic and not candidates:
                return []
            references = self._configuration_references() if candidates else defaultdict(list)
            reference_failure = None
            versions = [PluginCleanupVersion(package_id=pkg.manifest.package_id, package_version=pkg.manifest.version)
                        for pkg in candidates if _has_workspace_scope(pkg)]
            if versions:
                try:
                    async with asyncio.timeout(12):
                        workspace_references = await self._workspace_plugin_bindings.read_references(versions)
                except _CHECK_ERRORS as error:
                    # 原 Backend 不可读只阻止工作区作用域包，其他旧包仍可核引用。
                    reference_failure = f"references-unavailable:{type(error).__name__}: {error}"
                else:
                    for key, reasons in workspace_references.items():
                        references[key].extend(reasons)
            result: list[PluginCleanupEntry] = []
            for pkg in candidates if automatic else packages:
                if authorize:
                    authorize()
                package_id, version = _key(pkg)
                if selected is not None and _key(pkg) not in selected:
                    continue
                reasons = protection.get(_key(pkg)) or self._package_references(pkg, references)
                if not reasons and reference_failure and _has_workspace_scope(pkg):
                    reasons = [reference_failure]
                outcome = "retained" if reasons else "eligible"
                bytes_to_reclaim = 0
                if not reasons:
                    try:
                        if not automatic:
                            bytes_to_reclaim = await asyncio.to_thread(_size, pkg)
                        if automatic or selected is not None:
                            # 大小统计期间可能产生新读取；删除前再核进程与读取引用。
                            reasons = self._package_references(pkg, references)
                            if reasons:
                                outcome = "retained"
                            else:
                                if authorize:
                                    authorize()
                                await run_sync_shielded(owner.packages.uninstall, package_id, version,
                                    bundled_at_ns=pkg.bundled_at_ns)
                                owner.release_uninstalled(package_id, version)
                                outcome = "removed"
                    except _CHECK_ERRORS as error:
                        outcome, reasons = "retained", [f"remove-failed:{type(error).__name__}: {error}"]
                result.append(PluginCleanupEntry(package_id=package_id, package_version=version,
                    state=outcome, reasons=reasons, bytes=bytes_to_reclaim if outcome != "retained" else 0))
            return result
