"""内置制品的保留策略；引用与删除复用逐版本卸载的原生临界区。"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable
from contextlib import ExitStack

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
    PluginCleanupConfirmation,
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

    async def _uninstall_references(self, package: InstalledPluginPackage) -> list[str]:
        references = self._configuration_references()
        if _has_workspace_scope(package):
            workspace_references = await self._workspace_plugin_bindings.read_references([
                PluginCleanupVersion(package_id=package.manifest.package_id,
                                     package_version=package.manifest.version),
            ])
            for key, reasons in workspace_references.items():
                references[key].extend(reasons)
        return self._package_references(package, references)

    async def preflight_uninstall(self, package_id: str, version: str, *, installation_id: str) -> None:
        """按卸载 owner 的当前引用只读核验指定安装代。"""
        owner = self._service_plugins
        async with self._gateway_config_reload.mutation_guard(), self._registry.backend_topology_lock:
            package = await asyncio.to_thread(owner.packages.installed_metadata, package_id, version)
            if package.installation_id != installation_id:
                raise ValueError("插件安装记录已变化，请重新预检")
            active_references = await self._uninstall_references(package)
            if active_references:
                raise RuntimeError("插件包仍被引用，不能卸载: " + ", ".join(active_references))

    async def uninstall(self, package_id: str, version: str, *, installation_id: str) -> None:
        owner = self._service_plugins
        async with self._gateway_config_reload.mutation_guard(), self._registry.backend_topology_lock:
            package = await asyncio.to_thread(owner.packages.installed_metadata, package_id, version)
            await run_sync_shielded(owner.packages.uninstall, package_id, version, installation_id=installation_id,
                references=await self._uninstall_references(package))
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

    async def collect(self, *, confirmed: list[PluginCleanupConfirmation] | None = None,
                      check_access: Callable[[], None] | None = None,
                      automatic: bool = False) -> list[PluginCleanupEntry]:
        if not self._current:
            return []
        owner = self._service_plugins
        selected = None if confirmed is None else {
            (item.package_id, item.package_version): item.installation_id for item in confirmed
        }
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
        for package in candidates:
            key = _key(package)
            if selected is not None and selected[key] != package.installation_id:
                protection[key] = ["installation-changed:请重新预览"]
        candidates = [pkg for pkg in candidates if _key(pkg) not in protection]
        versions = [PluginCleanupVersion(package_id=pkg.manifest.package_id, package_version=pkg.manifest.version)
                    for pkg in candidates if _has_workspace_scope(pkg)]
        removing = automatic or selected is not None
        sizes: dict[tuple[str, str], int] = {}
        result: list[PluginCleanupEntry] = []
        with ExitStack() as routes:
            # 一批准备与提交共用原查询期限。路由冻结后，慢查询、磁盘统计均不占共享锁。
            query = None
            deadline = asyncio.get_running_loop().time() + 12
            workspace_references: dict[tuple[str, str], list[str]] = {}
            if versions:
                try:
                    async with self._gateway_config_reload.mutation_guard(), self._registry.backend_topology_lock:
                        query = routes.enter_context(self._workspace_plugin_bindings.reference_query(versions))
                    async with asyncio.timeout_at(deadline):
                        workspace_references = await query()
                except _CHECK_ERRORS as error:
                    query = None
                    for version in versions:
                        protection[version.package_id, version.package_version] = [
                            f"references-unavailable:{type(error).__name__}: {error}"
                        ]
            if not automatic:
                for pkg in candidates:
                    key = _key(pkg)
                    if key not in protection and not workspace_references.get(key):
                        try:
                            sizes[key] = await asyncio.to_thread(_size, pkg)
                        except _CHECK_ERRORS as error:
                            protection[key] = [f"remove-failed:{type(error).__name__}: {error}"]

            async with self._gateway_config_reload.mutation_guard(), self._registry.backend_topology_lock:
                references = self._configuration_references() if candidates else defaultdict(list)
                # 工作区回执没有覆盖 pending 变动的修订，阴性结果必须在原锁内由配置 owner 再确认。
                if removing and query is not None and any(
                    _has_workspace_scope(pkg) and _key(pkg) not in protection
                    and not workspace_references.get(_key(pkg))
                    for pkg in candidates
                ):
                    try:
                        async with asyncio.timeout_at(deadline):
                            workspace_references = await query()
                    except _CHECK_ERRORS as error:
                        for version in versions:
                            protection[version.package_id, version.package_version] = [
                                f"references-unavailable:{type(error).__name__}: {error}"
                            ]
                for key, reasons in workspace_references.items():
                    references[key].extend(reasons)
                inventory = {_key(pkg): pkg for pkg in packages}
                for pkg in candidates if automatic else packages:
                    key = _key(pkg)
                    package_id, version = key
                    if selected is not None and key not in selected:
                        continue
                    reasons = protection.get(key) or self._package_references(pkg, references)
                    outcome = "retained" if reasons else "eligible"
                    if removing and not reasons:
                        if check_access is not None:
                            check_access()
                        try:
                            await run_sync_shielded(
                                owner.packages.uninstall, package_id, version, installation_id=pkg.installation_id,
                                protected=(inventory[package_id, self._current[package_id]], rollback[package_id]),
                            )
                            owner.release_uninstalled(package_id, version)
                            outcome = "removed"
                        except _CHECK_ERRORS as error:
                            outcome, reasons = "retained", [f"remove-failed:{type(error).__name__}: {error}"]
                    result.append(PluginCleanupEntry(
                        package_id=package_id, package_version=version, installation_id=pkg.installation_id,
                        state=outcome, reasons=reasons, bytes=sizes.get(key, 0) if outcome != "retained" else 0,
                    ))
        return result
