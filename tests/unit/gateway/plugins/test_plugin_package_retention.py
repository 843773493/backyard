"""内置制品清理：失败保留原件、显式重试，以及交给统一维护调度的失败投影。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.gateway.plugins.package_retention import BundledPackageRetention
from app.gateway.plugins.packages import PluginPackageStore
from app.gateway.plugins.workspaces import WorkspacePluginBindings
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.server.maintenance_coordinator import (
    MaintenanceCoordinator,
    MaintenanceUnit,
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


def _install(store: PluginPackageStore, tmp_path: Path, version: str, *, scope: str = "gateway") -> None:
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
            "instance_scope": scope,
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


@pytest.mark.anyio
async def test_preflight_uninstall_reads_owner_references_without_removing_package(
    tmp_path: Path,
) -> None:
    bundled_store = PluginPackageStore(tmp_path / "packages")
    _install(bundled_store, tmp_path, REMOVABLE, scope="workspace")
    dependencies = _RetentionDependencies(bundled_store)
    stopped_workspace = (PACKAGE_ID, REMOVABLE)
    dependencies.workspace_plugin_bindings.read_references = lambda versions: _workspace_reference(
        stopped_workspace,
    )
    package = bundled_store.installed_metadata(*stopped_workspace)

    with pytest.raises(RuntimeError, match="workspace-stopped"):
        await dependencies.retention().preflight_uninstall(
            *stopped_workspace, installation_id=package.installation_id,
        )

    assert package.root.exists()
    assert dependencies.released == []

    with pytest.raises(ValueError, match="安装记录已变化"):
        await dependencies.retention().preflight_uninstall(
            *stopped_workspace, installation_id="replaced-installation",
        )


@pytest.mark.anyio
async def test_preflight_uninstall_includes_workspace_template_reference(
    bundled_store: PluginPackageStore,
) -> None:
    target = (PACKAGE_ID, REMOVABLE)
    dependencies = _RetentionDependencies(bundled_store)
    dependencies.gateway_config_reload.config.payload = {"plugins": {"workspace_defaults": {
        "entries": [{"package_id": PACKAGE_ID, "package_version": REMOVABLE,
                     "plugin_id": "demo", "enabled": False}],
    }}}
    package = bundled_store.installed_metadata(*target)

    with pytest.raises(RuntimeError, match="workspace-default:demo"):
        await dependencies.retention().preflight_uninstall(
            *target, installation_id=package.installation_id,
        )

    assert package.root.exists()


async def _workspace_reference(key: tuple[str, str]) -> dict[tuple[str, str], list[str]]:
    return {key: ["references-unavailable:workspace-stopped:idle-workspace"]}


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
        confirmed=[SimpleNamespace(package_id=PACKAGE_ID, package_version=REMOVABLE,
                                   installation_id=bundled_store.installed_metadata(PACKAGE_ID, REMOVABLE).installation_id)])
    assert entries[0].state == "retained"
    assert entries[0].reasons[0].startswith("remove-failed:OSError")


async def test_collect_failure_is_visible_and_waits_for_explicit_retry(
    bundled_store: PluginPackageStore,
) -> None:
    state = _RetentionDependencies(bundled_store)
    retention = state.retention()
    coordinator = MaintenanceCoordinator()
    task = MaintenanceUnit(OWNER_ID, retention.run_once)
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


@pytest.mark.parametrize("change", ["pending", "topology", "cancel", "revoked", "runtime", "failure", "reinstall"])
async def test_workspace_query_does_not_block_topology_or_lose_new_references(
    tmp_path: Path, change: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BACKYARD_GATEWAY_ROOT", str(tmp_path / "gateway"))
    store = PluginPackageStore(tmp_path / "packages")
    for version in (REMOVABLE, ROLLBACK, CURRENT):
        _install(store, tmp_path, version, scope="workspace")
    state = _RetentionDependencies(store)
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json")
    state.registry = registry
    lock = asyncio.Lock()
    state.gateway_config_reload.mutation_guard = lambda: lock
    workspace = "00000000-0000-4000-8000-000000000001"

    def add_target(key: str) -> None:
        registry.upsert(WorkspaceTarget(
            gateway_id=registry.gateway_id, workspace_id=key, name=key, root_path=str(tmp_path / key),
            backend_url="http://backend.test", connection_kind="local",
        ))

    add_target(workspace)
    entered = asyncio.Event()
    resume = asyncio.Event()
    calls = 0

    async def receive(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.url.path == "/api/internal/service-plugins/package-references"
        assert registry.route_reference_counts(workspace) == (1, 0)
        if calls == 1:
            entered.set()
            await resume.wait()
        else:
            assert lock.locked() and registry.backend_topology_lock.locked()
        if change == "failure":
            return httpx.Response(503)
        return httpx.Response(200, json={"request_id": request.headers["X-Request-ID"], "data": {
            "workspace_id": workspace, "backend_id": "00000000-0000-4000-8000-000000000099",
            "backend_generation": "original", "references": [{
                "package_id": PACKAGE_ID, "package_version": REMOVABLE, "plugin_id": "demo", "candidate_id": "new",
            }] if change == "pending" and calls > 1 else [],
        }})

    def check_access() -> None:
        if change == "revoked":
            raise PermissionError("已撤权")

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        state.workspace_plugin_bindings = WorkspacePluginBindings(registry, SimpleNamespace(client=client))
        retention = state.retention()
        task = asyncio.create_task(retention.collect(automatic=True, check_access=check_access))
        try:
            await asyncio.wait_for(entered.wait(), timeout=3)
            async with asyncio.timeout(1), lock, registry.backend_topology_lock:
                if change == "topology":
                    add_target("00000000-0000-4000-8000-000000000002")
                if change == "runtime":
                    state.service_plugins.references = lambda *_: ["process"]
                if change == "reinstall":
                    store.uninstall(PACKAGE_ID, REMOVABLE)
                    _install(store, tmp_path / "again", REMOVABLE, scope="workspace")
                if change == "cancel":
                    task.cancel()
            resume.set()
            if change in {"cancel", "revoked"}:
                with pytest.raises(asyncio.CancelledError if change == "cancel" else PermissionError):
                    await task
            else:
                entry, = await task
                assert entry.state == "retained" and entry.reasons
                if change == "pending":
                    assert calls == 2 and "candidate:new" in entry.reasons[0]
            assert registry.route_reference_counts(workspace) == (0, 0)
            assert _historical_root(store).is_dir()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            registry.close()


async def test_confirmed_installation_cannot_select_a_reinstalled_version(
    bundled_store: PluginPackageStore, tmp_path: Path,
) -> None:
    retention = _RetentionDependencies(bundled_store).retention()
    original, = [item for item in await retention.collect() if item.state == "eligible"]
    bundled_store.uninstall(PACKAGE_ID, REMOVABLE)
    _install(bundled_store, tmp_path / "again", REMOVABLE)
    _install(bundled_store, tmp_path / "again", "0.1.1")
    result, = await retention.collect(confirmed=[original])
    assert result.state == "retained" and result.installation_id != original.installation_id
    assert result.reasons[0].startswith("installation-changed:")
    assert _historical_root(bundled_store).is_dir()
