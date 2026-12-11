"""Gateway 升级/维护只读状态与维护动作；迁移执行仍归各数据 owner。"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import Annotated

import httpx
from boxteam_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Request

from app.core.failures import bounded_failure_text
from app.core.gateway_credentials import get_gateway_local_token
from app.core.update_units import UpdateRegistry
from app.gateway.auth import verify_gateway_token
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.registry.core import WorkspaceTarget
from app.gateway.routes._shared import get_registry
from app.gateway.server.maintenance_coordinator import MaintenanceCoordinator
from app.schemas.internal_v2.common import APIResponse
from app.schemas.update_status import (
    MaintenancePauseRequest,
    MaintenanceRetryRequest,
    MaintenanceStatusDTO,
    MaintenanceUnitDTO,
)

router = APIRouter(dependencies=[Depends(verify_gateway_token)])

# 状态读取只是本机回环的只读探测；超时或不可达都要显式投影，不能拖慢面板。
_WORKSPACE_STATUS_TIMEOUT_SECONDS = 1.5
_WORKSPACE_STATUS_CONCURRENCY = 4

_COORDINATOR_STATES: dict[str, str] = {
    "idle": "current", "pending": "pending", "running": "running", "paused": "paused", "failed": "error",
}


async def _workspace_units(
    registry: GatewayWorkspaceRegistry, target: WorkspaceTarget, *, request_id: str,
) -> list[MaintenanceUnitDTO]:
    workspace_id = target.workspace_id
    with registry.backend_management_routes(workspace_ids=(workspace_id,)) as routes:
        route, = routes
        async with httpx.AsyncClient(timeout=_WORKSPACE_STATUS_TIMEOUT_SECONDS, trust_env=False) as client:
            response = await client.get(
                route.base_url + "/api/internal/update-status",
                headers={
                    "X-Local-Token": get_gateway_local_token(),
                    "X-Request-ID": request_id,
                    "X-BoxTeam-Workspace-Id": workspace_id,
                },
            )
        response.raise_for_status()
        payload = APIResponse[MaintenanceStatusDTO].model_validate_json(response.content)
    if payload.code != 0 or payload.data is None or payload.request_id != request_id:
        raise ValueError("工作区升级状态回执与原请求不一致")
    return [
        MaintenanceUnitDTO(**{**unit.model_dump(), "workspace_id": workspace_id, "workspace_name": target.name})
        for unit in payload.data.units
    ]


def _unavailable(target: WorkspaceTarget, error: Exception) -> MaintenanceUnitDTO:
    return MaintenanceUnitDTO(
        owner_id="workspace_backend", tier="schema", resource="workspace",
        workspace_id=target.workspace_id, workspace_name=target.name,
        state="unavailable",
        error=bounded_failure_text(f"{type(error).__name__}: {error}", max_bytes=512),
    )


def _coordinator_units(coordinator: MaintenanceCoordinator | None) -> list[MaintenanceUnitDTO]:
    if coordinator is None:
        return []
    return [
        MaintenanceUnitDTO(
            owner_id=owner_id, tier="content", resource="gateway",
            state=_COORDINATOR_STATES[status["state"]],
            error=status["last_error"],
        )
        for owner_id, status in coordinator.statuses().items()
    ]


async def _status_payload(
    request: Request, registry: GatewayWorkspaceRegistry, request_id: str,
) -> MaintenanceStatusDTO:
    own: UpdateRegistry = request.app.state.update_registry
    coordinator: MaintenanceCoordinator | None = getattr(request.app.state, "maintenance_coordinator", None)
    units = [MaintenanceUnitDTO(**asdict(status)) for status in own.statuses()]
    units.extend(_coordinator_units(coordinator))
    targets = [target for target in registry.targets() if target.connection_kind == "local"]
    semaphore = asyncio.Semaphore(_WORKSPACE_STATUS_CONCURRENCY)

    async def collect(target: WorkspaceTarget) -> list[MaintenanceUnitDTO]:
        async with semaphore:
            try:
                return await _workspace_units(registry, target, request_id=request_id)
            except Exception as error:  # noqa: BLE001 - 单个工作区不可达必须投影为 unavailable
                return [_unavailable(target, error)]

    for group in await asyncio.gather(*(collect(target) for target in targets)):
        units.extend(group)
    return MaintenanceStatusDTO(units=units, paused=coordinator.paused if coordinator is not None else False)


def _coordinator(request: Request) -> MaintenanceCoordinator:
    coordinator: MaintenanceCoordinator | None = getattr(request.app.state, "maintenance_coordinator", None)
    if coordinator is None:
        raise HTTPException(503, "维护调度器尚未初始化")
    return coordinator


@router.get(
    "/api/gateway/maintenance/status",
    response_model=APIResponse[MaintenanceStatusDTO],
)
async def maintenance_status(
    request: Request,
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[MaintenanceStatusDTO]:
    return APIResponse(data=await _status_payload(request, registry, request_id), request_id=request_id)


@router.post(
    "/api/gateway/maintenance/pause",
    response_model=APIResponse[MaintenanceStatusDTO],
)
async def pause_maintenance(
    request: Request,
    body: MaintenancePauseRequest,
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[MaintenanceStatusDTO]:
    coordinator = _coordinator(request)
    coordinator.pause() if body.paused else coordinator.resume()
    return APIResponse(data=await _status_payload(request, registry, request_id), request_id=request_id)


@router.post(
    "/api/gateway/maintenance/retry",
    response_model=APIResponse[MaintenanceStatusDTO],
)
async def retry_maintenance(
    request: Request,
    body: MaintenanceRetryRequest,
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[MaintenanceStatusDTO]:
    coordinator = _coordinator(request)
    if body.owner_id not in coordinator.statuses():
        raise HTTPException(404, f"维护任务不存在: {body.owner_id}")
    coordinator.retry(body.owner_id)
    return APIResponse(data=await _status_payload(request, registry, request_id), request_id=request_id)
