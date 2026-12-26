"""用真实 Gateway 调度器验证一次预检故障及一次后台作业重试。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from app.core.update_units import UpdateUnit
from app.gateway.main import app
from app.gateway.server.maintenance_coordinator import MaintenanceUnit


def create_gateway_app():
    lifespan = app.router.lifespan_context
    fixture = Path(os.environ["BACKYARD_MAINTENANCE_TEST_FIXTURE"])

    async def maintenance() -> None:
        # 首次遇到可恢复的外部故障，重试时通过原调度器写入同一目标。
        if (fixture / "job-blocked").exists():
            raise OSError("维护测试目标暂不可写")
        (fixture / "job-completed").write_text("recovered", encoding="utf-8")

    async def misroute_status(request: httpx.Request) -> None:
        # 只向同一真实 Backend 请求另一挂载的状态，保留原 HTTP 回执及请求 ID。
        mismatch = fixture / "mismatched-status"
        if request.url.path != "/api/internal/update-status" or not mismatch.exists():
            return
        expected, actual = mismatch.read_text(encoding="utf-8").split()
        if request.headers.get("X-Backyard-Workspace-Id") == expected:
            request.headers["X-Backyard-Workspace-Id"] = actual

    @asynccontextmanager
    async def wrap(gateway):
        async with lifespan(gateway) as state:
            gateway.state.http_client.event_hooks["request"].append(misroute_status)
            gateway.state.update_registry.register(UpdateUnit(
                owner_id="readonly_preflight_probe", tier="schema", resource="gateway", target="1",
                preview=lambda: int((fixture / "missing-version").read_text(encoding="utf-8")),
            ))
            coordinator = gateway.state.maintenance_coordinator
            coordinator.register(MaintenanceUnit("retryable_maintenance_probe", maintenance))
            coordinator.schedule("retryable_maintenance_probe")
            yield state

    app.router.lifespan_context = wrap
    return app
