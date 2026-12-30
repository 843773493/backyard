"""Gateway 升级/维护只读状态与维护动作；迁移执行仍归各数据 owner。"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Annotated, Literal, cast

import httpx
from backyard_plugin_sdk.http import get_request_id, verify_local_control_request
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ValidationError

from app.core.failures import bounded_failure_text
from app.core.gateway_credentials import get_gateway_local_token
from app.core.shielded_cleanup import run_sync_shielded
from app.core.update_units import UpdateRegistry
from app.gateway.auth import verify_gateway_token
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.registry.core import WorkspaceTarget
from app.gateway.routes._shared import (
    get_registry,
    get_workspace_runtime_controller,
    require_installation_origin,
)
from app.gateway.runtime.controller import GatewayWorkspaceRuntimeController
from app.gateway.runtime.launcher_control import request_launcher_control
from app.gateway.server.maintenance_coordinator import MaintenanceCoordinator
from app.gateway.server.workspace_proxy import _http_client
from app.protocol.event_stream import (
    EVENT_HEARTBEAT,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
)
from app.protocol.http_operations import http_operation
from app.schemas.internal_v2.common import APIResponse
from app.schemas.update_status import (
    MaintenancePauseRequest,
    MaintenancePauseResultDTO,
    MaintenanceRetryRequest,
    MaintenanceSourceFailureDTO,
    MaintenanceStatusDTO,
    MaintenanceUnitDTO,
    WorkspaceUpdateStatusDTO,
)

router = APIRouter(dependencies=[Depends(verify_gateway_token)])


def _request_process_shutdown(request: Request) -> Callable[[], Awaitable[None]]:
    callback = request.scope.get("state", {}).get("request_process_shutdown")
    if callback is None:
        raise HTTPException(503, "当前 HTTP 进程未由受管 runner 启动")
    return cast(Callable[[], Awaitable[None]], callback)


@router.post("/api/gateway/internal/installation-update/stop-when-idle", include_in_schema=False,
             dependencies=[Depends(verify_local_control_request)])
@http_operation("local", "write")
async def stop_when_idle(
    controller: Annotated[GatewayWorkspaceRuntimeController, Depends(get_workspace_runtime_controller)],
    request_shutdown: Annotated[Callable[[], Awaitable[None]], Depends(_request_process_shutdown)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[bool]:
    accepted = await controller.stop_when_idle(request_shutdown, request_id=request_id)
    return APIResponse(data=accepted, request_id=request_id)


class WorkbenchUpdateStatus(BaseModel):
    status: Literal["unsupported", "idle", "running", "current", "updated", "blocked", "failed"]
    operation: str | None = None
    version: str | None = None
    current_version: str | None = None
    previous_version: str | None = None
    source_url: str | None = None
    backend_status: Literal["ready", "failed", "starting"] | None = None
    stage: Literal["checking", "preparing", "switching", "retrying"] | None = None
    transferred_bytes: int | None = None
    total_bytes: int | None = None
    error: str | None = None
    rollback_blocked_reason: str | None = None
    cursor: str | None = None


class InstallationAction(BaseModel, extra="forbid"):
    action: Literal["start", "rollback", "retry"]
    operation: str | None
    version: str | None = None


async def _workbench_update(action: str, token: str, **options: str | None) -> WorkbenchUpdateStatus:
    endpoint = os.environ.get("BACKYARD_LAUNCHER_CONTROL")
    if endpoint is None or os.environ.get("BACKYARD_LINUX_NPM_UPDATE") != "1":
        if action != "status":
            raise HTTPException(409, "当前 Gateway 不是支持在线更新的 Linux npm 安装")
        return WorkbenchUpdateStatus(status="unsupported")
    try:
        result = await request_launcher_control(json.loads(endpoint)["address"], {
            "operation": "npm_update", "action": action, "token": token, **options,
        }, timeout_seconds=20 if action == "observe" else 5)
        return WorkbenchUpdateStatus.model_validate(result)
    except (OSError, RuntimeError, TimeoutError, ValueError) as error:
        raise HTTPException(503, bounded_failure_text(str(error), max_bytes=512)) from error


@router.get("/api/gateway/maintenance/installation-update", include_in_schema=False,
            dependencies=[Depends(require_installation_origin)])
@http_operation("gateway", "read")
async def workbench_update_status(
    response: Response,
    token: Annotated[str, Depends(verify_gateway_token)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[WorkbenchUpdateStatus]:
    response.headers["Cache-Control"] = "no-store"
    return APIResponse(data=await _workbench_update("status", token), request_id=request_id)


@router.post("/api/gateway/maintenance/installation-update", include_in_schema=False,
             dependencies=[Depends(require_installation_origin)])
@http_operation("gateway", "write")
async def start_workbench_update(
    action: InstallationAction, response: Response,
    token: Annotated[str, Depends(verify_gateway_token)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[WorkbenchUpdateStatus]:
    response.headers["Cache-Control"] = "no-store"
    if action.action == "retry":
        raise HTTPException(409, "Gateway 已运行，无需重试启动")
    if (action.action == "rollback") != bool(action.version):
        raise HTTPException(400, "回退操作必须明确指定上一版")
    result = await _workbench_update(action.action, token, expected_operation=action.operation, version=action.version)
    return APIResponse(data=result, request_id=request_id)


@router.get("/api/gateway/maintenance/installation-update/events", include_in_schema=False,
            dependencies=[Depends(require_installation_origin)])
@http_operation("gateway", "subscribe")
async def workbench_update_events(token: Annotated[str, Depends(verify_gateway_token)]) -> StreamingResponse:
    initial = await _workbench_update("status", token)

    async def events():
        snapshot = initial
        yield encode_event("installation_update", snapshot)
        while snapshot.cursor:
            changed = await _workbench_update("observe", token, cursor=snapshot.cursor)
            yield EVENT_HEARTBEAT if snapshot == changed else encode_event("installation_update", changed)
            snapshot = changed

    return StreamingResponse(events(), media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS)


# 状态读取只是本机回环的只读探测；超时或不可达都要显式投影，不能拖慢面板。
_WORKSPACE_STATUS_TIMEOUT_SECONDS = 1.5
_WORKSPACE_STATUS_CONCURRENCY = 4

async def _workspace_units(
    registry: GatewayWorkspaceRegistry, target: WorkspaceTarget, client: httpx.AsyncClient, *, request_id: str,
) -> list[MaintenanceUnitDTO]:
    workspace_id = target.workspace_id
    with registry.backend_management_routes(workspace_ids=(workspace_id,)) as routes:
        if len(routes) != 1:
            raise LookupError("工作区没有唯一的 Backend 管理路由")
        route = routes[0]
        async with asyncio.timeout(_WORKSPACE_STATUS_TIMEOUT_SECONDS):
            response = await client.get(
                route.base_url + "/api/internal/update-status",
                headers={
                    "X-Local-Token": get_gateway_local_token(),
                    "X-Request-ID": request_id,
                    "X-Backyard-Workspace-Id": workspace_id,
                },
            )
        if any(lease.invalidated.is_set() for lease in route.leases):
            raise LookupError("工作区升级状态读取期间管理路由失效")
    response.raise_for_status()
    try:
        payload = APIResponse[WorkspaceUpdateStatusDTO].model_validate_json(response.content)
    except ValidationError as error:
        raise ValueError("工作区升级状态回执格式无效") from error
    if (
        payload.code != 0 or payload.data is None or payload.request_id != request_id
        or response.headers.get("X-Request-ID") != request_id
    ):
        raise ValueError("工作区升级状态回执与原请求不一致")
    if payload.data.workspace_id != workspace_id or any(unit.workspace_id != workspace_id for unit in payload.data.units):
        raise ValueError("工作区升级状态回执归属与管理路由不一致")
    return [unit.model_copy(update={"workspace_name": target.name}) for unit in payload.data.units]


async def _status_payload(
    registry: GatewayWorkspaceRegistry, own: UpdateRegistry, coordinator: MaintenanceCoordinator | None,
    client: httpx.AsyncClient, request_id: str,
) -> MaintenanceStatusDTO:
    units = [MaintenanceUnitDTO(**asdict(status)) for status in await run_sync_shielded(own.statuses)]
    source_failures: list[MaintenanceSourceFailureDTO] = []
    targets = [target for target in registry.targets() if target.connection_kind == "local"]
    semaphore = asyncio.Semaphore(_WORKSPACE_STATUS_CONCURRENCY)

    async def collect(target: WorkspaceTarget) -> list[MaintenanceUnitDTO] | MaintenanceSourceFailureDTO:
        async with semaphore:
            try:
                return await _workspace_units(registry, target, client, request_id=request_id)
            except (LookupError, OSError, RuntimeError, ValueError, httpx.HTTPError) as error:
                return MaintenanceSourceFailureDTO(
                    workspace_id=target.workspace_id, workspace_name=target.name,
                    error=bounded_failure_text(f"{type(error).__name__}: {error}", max_bytes=512),
                )

    for group in await asyncio.gather(*(collect(target) for target in targets)):
        if isinstance(group, MaintenanceSourceFailureDTO):
            source_failures.append(group)
        else:
            units.extend(group)
    local = coordinator.status() if coordinator is not None else MaintenancePauseResultDTO(units=[])
    return MaintenanceStatusDTO(units=[*units, *local.units], paused=local.paused,
                                pause_action=local.pause_action, source_failures=source_failures)


def _coordinator(request: Request) -> MaintenanceCoordinator | None:
    return getattr(request.app.state, "maintenance_coordinator", None)


@router.get(
    "/api/gateway/maintenance/status",
    response_model=APIResponse[MaintenanceStatusDTO],
)
@http_operation("gateway", "read")
async def maintenance_status(
    request: Request,
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    coordinator: Annotated[MaintenanceCoordinator | None, Depends(_coordinator)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[MaintenanceStatusDTO]:
    data = await _status_payload(registry, request.app.state.update_registry, coordinator,
                                 _http_client(request), request_id)
    return APIResponse(data=data, request_id=request_id)


@router.post(
    "/api/gateway/maintenance/pause",
    response_model=APIResponse[MaintenancePauseResultDTO],
)
@http_operation("gateway", "write")
async def pause_maintenance(
    body: MaintenancePauseRequest,
    coordinator: Annotated[MaintenanceCoordinator | None, Depends(_coordinator)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[MaintenancePauseResultDTO]:
    if coordinator is None:
        raise HTTPException(503, "维护调度器尚未初始化")
    return APIResponse(data=coordinator.set_paused(body.paused), request_id=request_id)


@router.post(
    "/api/gateway/maintenance/retry",
    response_model=APIResponse[MaintenanceUnitDTO],
)
@http_operation("gateway", "write")
async def retry_maintenance(
    body: MaintenanceRetryRequest,
    coordinator: Annotated[MaintenanceCoordinator | None, Depends(_coordinator)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[MaintenanceUnitDTO]:
    if coordinator is None:
        raise HTTPException(503, "维护调度器尚未初始化")
    try:
        result = coordinator.retry(body.owner_id)
    except KeyError as error:
        raise HTTPException(404, f"维护任务不存在: {body.owner_id}") from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    return APIResponse(data=result, request_id=request_id)
