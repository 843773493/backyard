"""升级单元、来源诊断及 owner 动作回执的路由契约。"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from app.core.update_units import UpdateRegistry, UpdateUnit
from app.gateway.routes.maintenance import (
    _status_payload,
    pause_maintenance,
    retry_maintenance,
)
from app.gateway.server.maintenance_coordinator import (
    MaintenanceCoordinator,
    MaintenanceTask,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.update_status import (
    MaintenancePauseRequest,
    MaintenanceRetryRequest,
    MaintenanceUnitDTO,
    WorkspaceUpdateStatusDTO,
)


class _Registry:
    def targets(self):
        return [SimpleNamespace(workspace_id=identity, name=identity, connection_kind="local")
                for identity in ("available", "unreachable", "wrong-owner")]

    @contextmanager
    def backend_management_routes(self, *, workspace_ids):
        workspace_id, = workspace_ids
        if workspace_id == "unreachable":
            raise LookupError("Backend 管理路由已失效")
        yield (SimpleNamespace(base_url="http://backend.test", leases=()),)


async def test_status_preserves_unit_owner_and_reports_source_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = UpdateRegistry()
    registry.register(UpdateUnit(
        owner_id="gateway_state", tier="schema", resource="gateway", target="21", preview=lambda: 20,
    ))
    monkeypatch.setattr("app.gateway.routes.maintenance.get_gateway_local_token", lambda: "test-token")

    def backend(request: httpx.Request) -> httpx.Response:
        identity = request.headers["X-Backyard-Workspace-Id"]
        request_id = request.headers["X-Request-ID"]
        assert request.url.path == "/api/internal/update-status"
        assert request.headers["X-Local-Token"] == "test-token"
        # 外层身份正确时也不能改写单元归属。
        unit = MaintenanceUnitDTO(owner_id="workspace_state", tier="schema", resource="workspace",
                                  workspace_id=identity if identity == "available" else "other",
                                  state="error", error="无法读取版本账本")
        data = WorkspaceUpdateStatusDTO(workspace_id=identity, units=[unit])
        return httpx.Response(200, headers={"X-Request-ID": request_id},
                              json=APIResponse(data=data, request_id=request_id).model_dump())

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as client:
        status = await _status_payload(_Registry(), registry, None, client, "request-1")
    assert [(unit.owner_id, unit.workspace_id) for unit in status.units] == [
        ("gateway_state", None), ("workspace_state", "available"),
    ]
    gateway, workspace = status.units
    assert (gateway.current, gateway.target, gateway.state) == ("20", "21", "pending")
    assert workspace.workspace_name == "available"
    assert workspace.error == "无法读取版本账本" and not workspace.can_retry
    assert [(failure.workspace_id, failure.workspace_name) for failure in status.source_failures] == [
        ("unreachable", "unreachable"), ("wrong-owner", "wrong-owner"),
    ]
    assert "管理路由已失效" in status.source_failures[0].error
    assert "归属" in status.source_failures[1].error
    assert status.pause_action is None


async def test_pause_and_retry_return_only_the_coordinator_projection() -> None:
    coordinator = MaintenanceCoordinator()
    attempts = 0

    async def run() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("暂时无法清理")

    owner_id = "bundled_plugin_retention"
    coordinator.register(MaintenanceTask(owner_id, run))
    coordinator.schedule(owner_id)
    await coordinator.run_round()
    failed, = coordinator.status().units
    assert failed.state == "error" and failed.can_retry

    paused = await pause_maintenance(MaintenancePauseRequest(paused=True), coordinator, "request-2")
    assert paused.data is not None and paused.data.paused
    assert paused.data.pause_action == "resume"
    assert paused.data.units == [failed]

    retried = await retry_maintenance(MaintenanceRetryRequest(owner_id=owner_id), coordinator, "request-3")
    assert retried.data is not None
    assert retried.data.owner_id == owner_id and retried.data.state == "paused"
    assert retried.data.error is None and not retried.data.can_retry
    with pytest.raises(HTTPException) as conflict:
        await retry_maintenance(MaintenanceRetryRequest(owner_id=owner_id), coordinator, "request-4")
    assert conflict.value.status_code == 409

    resumed = await pause_maintenance(MaintenancePauseRequest(paused=False), coordinator, "request-5")
    assert resumed.data is not None and not resumed.data.paused
    assert resumed.data.pause_action == "pause"
    pending, = resumed.data.units
    assert pending.state == "pending" and pending.owner_id == owner_id
    await coordinator.run_round()
    assert attempts == 2
    assert coordinator.status().units[0].state == "current"
    with pytest.raises(HTTPException) as missing:
        await retry_maintenance(MaintenanceRetryRequest(owner_id="missing"), coordinator, "request-6")
    assert missing.value.status_code == 404
