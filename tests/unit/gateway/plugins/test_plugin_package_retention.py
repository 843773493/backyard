"""内置制品清理：失败保留原件、显式重试，以及交给统一维护调度的失败投影。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.gateway.plugins.package_retention import BundledPackageRetention
from app.gateway.plugins.packages import PluginPackageStore
from app.gateway.server.maintenance_coordinator import (
    MaintenanceCoordinator,
    MaintenanceTask,
)
from app.schemas.gateway.plugin_installation import PluginCleanupVersion

PACKAGE_ID = "backyard.bundled.demo"
CURRENT = "0.2.0"
ROLLBACK = "0.1.0"
REMOVABLE = "0.0.9"
OWNER_ID = "bundled_plugin_retention"


class _RetentionDependencies:
    """只提供保留策略真正读取的 owner 投影；failures_remaining 注入临界区失败。"""

    def __init__(self, store: PluginPackageStore) -> None:
        self.failures_remaining = 0
        self.released: list[tuple[str, str]] = []
        self.service_plugins = SimpleNamespace(
            packages=store,
            references=lambda *_key: [],
            release_uninstalled=lambda package_id, version: self.released.append((package_id, version)),
        )
        self.workspace_plugin_bindings = SimpleNamespace(
            read_references=self._read_references,
        )
        self.gateway_config_reload = SimpleNamespace(
            config=SimpleNamespace(payload={}),
            mutation_guard=self._guard,
        )
        self.registry = SimpleNamespace(targets=list, backend_topology_lock=self._guard())
        self.gateway_state = SimpleNamespace(list_pending_config_candidates=lambda config_domain: [])
        self.skill_source_owner = SimpleNamespace(read_references=lambda *_key: [])

    def retention(self) -> BundledPackageRetention:
        return BundledPackageRetention({PACKAGE_ID: CURRENT},
            config_reload=self.gateway_config_reload, registry=self.registry, state_store=self.gateway_state,
            workspace_bindings=self.workspace_plugin_bindings, runtime=self.service_plugins,
            skill_sources=self.skill_source_owner)

    def _guard(self) -> _Guard:
        return _Guard(self)

    async def _read_references(self, versions: list[PluginCleanupVersion]) -> dict[tuple[str, str], list[str]]:
        return {}


class _Guard:
    """充当配置变更锁；注入失败时在临界区入口报错。"""

    def __init__(self, owner: _RetentionDependencies) -> None:
        self._owner = owner

    async def __aenter__(self) -> None:
        if self._owner.failures_remaining:
            self._owner.failures_remaining -= 1
            raise RuntimeError("配置锁不可用")

    async def __aexit__(self, *_: object) -> bool:
        return False


def _install(store: PluginPackageStore, tmp_path: Path, version: str) -> None:
    package_root = tmp_path / "sources" / f"{PACKAGE_ID}-{version}"
    guide = package_root / "guide" / "SKILL.md"
    guide.parent.mkdir(parents=True)
    guide.write_text("---\nname: demo-guide\ndescription: Demo guide\n---\n\nGuide.\n", encoding="utf-8")
    manifest = {
        "manifest_version": 1,
        "package_id": PACKAGE_ID,
        "version": version,
        "name": PACKAGE_ID,
        "extension_contract_version": 1,
        "plugins": [{
            "id": "demo",
            "name": f"demo {version}",
            "instance_scope": "gateway",
            "requires": [{"extension_point": "skills", "version": 1}],
            "contributes": {"skills": [{"id": "guide", "path": "guide"}]},
        }],
    }
    (package_root / "plugin.jsonc").write_text(json.dumps(manifest), encoding="utf-8")
    store.install_directory(package_root, bundled=True)


@pytest.fixture
def bundled_store(tmp_path: Path) -> PluginPackageStore:
    """当前版本 + 回滚版本 + 更早的旧版本；只有最老的版本可自动清理。"""
    store = PluginPackageStore(tmp_path / "packages")
    for version in (REMOVABLE, ROLLBACK, CURRENT):
        _install(store, tmp_path, version)
    return store


def _historical_root(store: PluginPackageStore) -> Path:
    return store.root / PACKAGE_ID / REMOVABLE


async def test_run_once_removes_unreferenced_historical_version(bundled_store: PluginPackageStore) -> None:
    state = _RetentionDependencies(bundled_store)
    retention = state.retention()

    assert await retention.run_once() == "removed 1 of 1"
    assert not _historical_root(bundled_store).exists()
    assert bundled_store.package_root(PACKAGE_ID, ROLLBACK).is_dir()
    assert state.released == [(PACKAGE_ID, REMOVABLE)]


async def test_run_once_keeps_package_when_uninstall_fails(
    bundled_store: PluginPackageStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _RetentionDependencies(bundled_store)
    retention = state.retention()

    def fail(*_: object, **__: object) -> None:
        raise OSError("磁盘只读")

    monkeypatch.setattr(bundled_store, "uninstall", fail)

    assert await retention.run_once() == "removed 0 of 1"
    assert _historical_root(bundled_store).is_dir()
    assert state.released == []
    entries = await retention.collect(
        confirmed=[SimpleNamespace(package_id=PACKAGE_ID, package_version=REMOVABLE)])
    assert entries[0].state == "retained"
    assert entries[0].reasons[0].startswith("remove-failed:OSError")


async def test_collect_failure_is_visible_and_waits_for_explicit_retry(
    bundled_store: PluginPackageStore,
) -> None:
    state = _RetentionDependencies(bundled_store)
    retention = state.retention()
    coordinator = MaintenanceCoordinator()
    task = MaintenanceTask(OWNER_ID, retention.run_once)
    coordinator.register(task)

    state.failures_remaining = 1
    coordinator.schedule(OWNER_ID)
    assert await coordinator.run_round(budget_seconds=5.0) is False
    failed = coordinator.status().units[0]
    assert (failed.state, task.runs, task.last_result) == ("error", 0, None)
    assert failed.can_retry
    assert "配置锁不可用" in str(failed.error)
    assert _historical_root(bundled_store).is_dir()

    coordinator.schedule(OWNER_ID)
    assert await coordinator.run_round(budget_seconds=5.0) is False
    assert coordinator.status().units[0].state == "error"
    assert task.runs == 0
    assert _historical_root(bundled_store).is_dir()

    coordinator.retry(OWNER_ID)
    assert await coordinator.run_round(budget_seconds=5.0) is False
    recovered = coordinator.status().units[0]
    assert (recovered.state, task.runs, recovered.error) == ("current", 1, None)
    assert not recovered.can_retry
    assert task.last_result == "removed 1 of 1"
    assert not _historical_root(bundled_store).exists()
