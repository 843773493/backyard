"""Gateway 升级/维护状态路由的投影与降级测试。"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core.update_units import UpdateRegistry, UpdateUnit
from app.gateway.routes.maintenance import (
    maintenance_status,
    pause_maintenance,
    retry_maintenance,
)
from app.gateway.server.maintenance_coordinator import (
    MaintenanceCoordinator,
    MaintenanceTask,
)


class _Registry:
    def __init__(self, *, fail: bool = False) -> None:
        self._fail = fail
        self.targets_called = 0

    def targets(self):
        self.targets_called += 1
        return [SimpleNamespace(workspace_id="ws-1", name="演示工作区", connection_kind="local")]

    @contextmanager
    def backend_management_routes(self, *, workspace_ids):
        assert workspace_ids == ("ws-1",)
        if self._fail:
            raise LookupError("Backend 管理路由已失效")
        raise AssertionError("本用例不应走到成功分支")


def _request(registry: UpdateRegistry, own: _Registry, coordinator=None) -> SimpleNamespace:
    state = SimpleNamespace(update_registry=registry)
    if coordinator is not None:
        state.maintenance_coordinator = coordinator
    return SimpleNamespace(app=SimpleNamespace(state=state))


def _gateway_registry(units: list[UpdateUnit]) -> UpdateRegistry:
    registry = UpdateRegistry()
    registry.extend(units)
    return registry


async def test_status_projects_registry_units() -> None:
    own = _Registry(fail=True)
    registry = _gateway_registry([
        UpdateUnit(owner_id="gateway_state", tier="schema", resource="gateway", target="21", preview=lambda: 20),
    ])
    response = await maintenance_status(request=_request(registry, own), registry=own, request_id="request-1")
    assert response.request_id == "request-1"
    assert response.data is not None
    gateway_unit = next(unit for unit in response.data.units if unit.owner_id == "gateway_state")
    assert gateway_unit.current == "20"
    assert gateway_unit.target == "21"
    assert gateway_unit.state == "pending"
    assert gateway_unit.workspace_id is None
    # 不可达工作区必须显式投影，不能从面板消失。
    unavailable = next(unit for unit in response.data.units if unit.workspace_id == "ws-1")
    assert unavailable.state == "unavailable"
    assert unavailable.resource == "workspace"
    # 范围列必须能显示工作区名，而不是只给裸 ID。
    assert unavailable.workspace_name == "演示工作区"
    assert unavailable.error is not None and "管理路由" in unavailable.error


async def test_status_surfaces_preview_failure() -> None:
    def broken() -> int:
        raise RuntimeError("无法读取版本账本")

    own = _Registry(fail=True)
    registry = _gateway_registry([
        UpdateUnit(owner_id="gateway_state", tier="schema", resource="gateway", target="21", preview=broken),
    ])
    response = await maintenance_status(request=_request(registry, own), registry=own, request_id="request-2")
    assert response.data is not None
    unit = next(unit for unit in response.data.units if unit.owner_id == "gateway_state")
    assert unit.state == "error"
    assert unit.current is None
    assert unit.error is not None and "无法读取版本账本" in unit.error


async def test_coordinator_units_and_pause_state_are_projected() -> None:
    coordinator = MaintenanceCoordinator()

    async def run() -> str:
        return "removed 1"

    coordinator.register(MaintenanceTask("bundled_plugin_retention", run))
    coordinator.pause()
    coordinator.schedule("bundled_plugin_retention")
    own = _Registry(fail=True)
    registry = _gateway_registry([])
    response = await maintenance_status(
        request=_request(registry, own, coordinator), registry=own, request_id="request-3",
    )
    assert response.data is not None
    assert response.data.paused is True
    unit = next(unit for unit in response.data.units if unit.owner_id == "bundled_plugin_retention")
    assert unit.state == "paused"
    assert unit.tier == "content"
    assert unit.resource == "gateway"


async def test_pause_and_retry_actions_update_coordinator() -> None:
    coordinator = MaintenanceCoordinator()

    async def run() -> None:
        return None

    coordinator.register(MaintenanceTask("bundled_plugin_retention", run))
    own = _Registry(fail=True)
    registry = _gateway_registry([])
    request = _request(registry, own, coordinator)
    paused = await pause_maintenance(
        request=request, body=SimpleNamespace(paused=True), registry=own, request_id="request-4",
    )
    assert paused.data is not None and paused.data.paused is True
    resumed = await pause_maintenance(
        request=request, body=SimpleNamespace(paused=False), registry=own, request_id="request-5",
    )
    assert resumed.data is not None and resumed.data.paused is False
    retried = await retry_maintenance(
        request=request, body=SimpleNamespace(owner_id="bundled_plugin_retention"), registry=own,
        request_id="request-6",
    )
    assert retried.data is not None
    with pytest.raises(HTTPException):
        await retry_maintenance(
            request=request, body=SimpleNamespace(owner_id="missing"), registry=own, request_id="request-7",
        )
