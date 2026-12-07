"""内置制品的保留策略；引用与删除复用逐版本卸载的原生临界区。"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable

import httpx
from portalocker.exceptions import LockException
from starlette.datastructures import State

from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.plugins.packages import InstalledPluginPackage
from app.gateway.runtime.service_plugins.runtime import (
    gateway_plugin_bindings,
    workspace_default_bindings,
)
from app.schemas.gateway.plugin_installation import (
    PluginCleanupEntry,
    PluginCleanupVersion,
)
from app.schemas.gateway.service_plugin_workspace import WorkspacePluginCreation

logger = logging.getLogger(__name__)
_CHECK_ERRORS = (ValueError, LookupError, RuntimeError, OSError, httpx.HTTPError, LockException)


async def configuration_references(state: State, *, workspace: bool) -> dict[tuple[str, str], list[str]]:
    """调用方持配置和拓扑锁；同批只读取一次原工作区 owner。"""
    references: dict[tuple[str, str], list[str]] = defaultdict(list)
    payload = state.gateway_config_reload.config.payload
    for binding in gateway_plugin_bindings(payload):
        references[binding.package_id, binding.package_version].append(f"configuration:{binding.plugin_id}")
    for binding in workspace_default_bindings(payload):
        references[binding.package_id, binding.package_version].append(f"workspace-default:{binding.plugin_id}")
    for target in state.registry.targets():
        if target.plugin_creation is not None:
            creation = WorkspacePluginCreation.model_validate(target.plugin_creation)
            for binding in creation.bindings:
                references[binding.package_id, binding.package_version].append(
                    f"workspace-create:{target.workspace_id}:{creation.intent_id}:{binding.plugin_id}")
    for pending in state.gateway_state.list_pending_config_candidates(config_domain="gateway"):
        for binding in [*gateway_plugin_bindings(pending.payload), *workspace_default_bindings(pending.payload)]:
            references[binding.package_id, binding.package_version].append(f"candidate:{pending.candidate_id}:{binding.plugin_id}")
    coordinator = state.workspace_plugin_bindings
    workspace_bindings = await coordinator.read_references() if workspace else coordinator.referenced_bindings()
    for binding in workspace_bindings:
        references[binding.package_id, binding.package_version].append(
            f"workspace-configuration:{binding.workspace_id}:{binding.plugin_id}")
    return references


def package_references(state: State, package: InstalledPluginPackage,
                       references: dict[tuple[str, str], list[str]]) -> list[str]:
    key = package.manifest.package_id, package.manifest.version
    return [*references.get(key, ()), *state.service_plugins.references(*key),
            *state.skill_source_owner.read_references(*key)]


def _key(package: InstalledPluginPackage) -> tuple[str, str]:
    return package.manifest.package_id, package.manifest.version


def _size(package: InstalledPluginPackage) -> int:
    return sum(item.stat().st_size for item in package.root.rglob("*") if item.is_file())


def _has_workspace_scope(package: InstalledPluginPackage) -> bool:
    return any(plugin.instance_scope == "workspace" for plugin in package.manifest.plugins)


class BundledPackageRetention:
    def __init__(self, state: State, current: dict[str, str]) -> None:
        self._state = state
        self._current = current
        self._scheduled = asyncio.Event()

    def bundled_state(self, package: InstalledPluginPackage) -> str | None:
        package_id, version = _key(package)
        if self._current.get(package_id) == version:
            return "current"
        return "historical" if package.bundled_at_ns is not None else None

    def schedule(self) -> None:
        if self._current:
            self._scheduled.set()

    async def run(self) -> None:
        while True:
            await self._scheduled.wait()
            # 整批更新中的多个配置提交合并为一次检查。
            await asyncio.sleep(1)
            self._scheduled.clear()
            try:
                entries = await self.collect(automatic=True)
            except _CHECK_ERRORS:
                logger.exception("内置插件清理未完成")
            else:
                for entry in entries:
                    if entry.state == "removed":
                        logger.info("已清理旧内置插件 %s@%s", entry.package_id, entry.package_version)
                    elif self._reference_incomplete(entry):
                        logger.warning("跳过内置插件清理 %s@%s: %s",
                                       entry.package_id, entry.package_version, "; ".join(entry.reasons))

    @staticmethod
    def _reference_incomplete(entry: PluginCleanupEntry) -> bool:
        return any(reason.startswith(("references-unavailable:", "remove-failed:")) for reason in entry.reasons)

    async def collect(self, *, confirmed: list[PluginCleanupVersion] | None = None,
                      automatic: bool = False, authorize: Callable[[], None] | None = None) -> list[PluginCleanupEntry]:
        if not self._current:
            return []
        state = self._state
        owner = state.service_plugins
        selected = None if confirmed is None else {(item.package_id, item.package_version) for item in confirmed}
        async with state.gateway_config_reload.mutation_guard(), state.registry.backend_topology_lock:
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
            references: dict[tuple[str, str], list[str]] = {}
            reference_failure = None
            if candidates:
                if any(_has_workspace_scope(pkg) for pkg in candidates):
                    try:
                        async with asyncio.timeout(12):
                            references = await configuration_references(state, workspace=True)
                    except _CHECK_ERRORS as error:
                        # 原 Backend 不可读只阻止工作区作用域包，其他旧包仍可核引用。
                        reference_failure = f"references-unavailable:{type(error).__name__}: {error}"
                        references = await configuration_references(state, workspace=False)
                else:
                    references = await configuration_references(state, workspace=False)
            result: list[PluginCleanupEntry] = []
            for pkg in candidates if automatic else packages:
                if authorize:
                    authorize()
                package_id, version = _key(pkg)
                if selected is not None and _key(pkg) not in selected:
                    continue
                reasons = protection.get(_key(pkg)) or package_references(state, pkg, references)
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
                            reasons = package_references(state, pkg, references)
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
