"""受认证的本机进程控制；只向原 HTTP server 请求退出。"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import cast

from backyard_plugin_sdk.http import (
    get_request_id,
    verify_local_control_request,
    verify_runtime_control_token,
)
from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request

from app.backend_lifecycle import (
    BACKEND_LIFESPAN_CLOSE_TIMEOUT_SECONDS,
    BackendLifespan,
    WorkspaceMembershipRejected,
)
from app.core.failures import failure_detail
from app.core.mounted_workspaces import MountedWorkspace
from app.core.workspace_identity import validate_workspace_id
from app.protocol.http_operations import http_operation
from app.schemas.internal_v2.common import APIResponse
from app.schemas.runtime_control import (
    RuntimeShutdownAccepted,
    RuntimeShutdownRequest,
    RuntimeWorkspaceMembership,
    RuntimeWorkspaceMountRequest,
)

router = APIRouter(
    prefix="/api/internal/runtime", include_in_schema=False,
    dependencies=[Depends(verify_local_control_request), Depends(verify_runtime_control_token)],
)


@router.post("/shutdown", response_model=APIResponse[RuntimeShutdownAccepted])
@http_operation("local", "write")
async def shutdown(
    payload: RuntimeShutdownRequest, request: Request, background: BackgroundTasks,
    request_id: str = Depends(get_request_id),
) -> APIResponse[RuntimeShutdownAccepted]:
    _require_process(payload)
    state = request.scope.get("state", {})
    callback = cast(Callable[[], Awaitable[None]] | None, state.get("request_process_shutdown"))
    if callback is None:
        raise HTTPException(status_code=503, detail="当前 HTTP 进程未由受管 runner 启动")
    http_drain_seconds = state.get("process_shutdown_http_drain_seconds")
    if http_drain_seconds is None:
        raise HTTPException(status_code=503, detail="当前 HTTP 进程未配置连接排空期限")
    accepted = RuntimeShutdownAccepted(
        **payload.model_dump(),
        accepted=True,
        grace_period_seconds=http_drain_seconds + BACKEND_LIFESPAN_CLOSE_TIMEOUT_SECONDS,
    )
    # ACK 发出后由同一事件循环请求原 Uvicorn 退出；不把已接受冒充实际退出。
    background.add_task(callback)
    return APIResponse(data=accepted, request_id=request_id)


def _require_process(payload: RuntimeShutdownRequest) -> None:
    if payload.process_id != os.getpid() or payload.backend_generation != os.environ.get("BACKYARD_BACKEND_GENERATION"):
        raise HTTPException(status_code=409, detail="请求的 Backend 进程或 generation 已变化")


def _workspace_runtime(request: Request) -> BackendLifespan:
    lifecycle = cast(BackendLifespan | None, request.app.state.workspace_lifespan)
    if lifecycle is None or lifecycle.registry is None:
        raise HTTPException(status_code=503, detail="Backend 尚未初始化")
    return lifecycle


def _membership(
    lifecycle: BackendLifespan, payload: RuntimeShutdownRequest, request_id: str,
) -> APIResponse[RuntimeWorkspaceMembership]:
    assert lifecycle.registry is not None
    mounted = lifecycle.registry.mounted_workspaces
    return APIResponse(data=RuntimeWorkspaceMembership(
        process_id=payload.process_id, backend_generation=payload.backend_generation,
        workspace_ids=mounted.workspace_ids, mount_manifest_digest=mounted.manifest_digest,
    ), request_id=request_id)


@router.put("/mounts/{workspace_id}", response_model=APIResponse[RuntimeWorkspaceMembership])
@http_operation("local", "write")
async def mount_workspace(
    workspace_id: str, payload: RuntimeWorkspaceMountRequest, request: Request,
    request_id: str = Depends(get_request_id),
) -> APIResponse[RuntimeWorkspaceMembership]:
    _require_process(payload)
    lifecycle = _workspace_runtime(request)
    workspace_root = Path(payload.workspace_root)
    if not workspace_root.is_absolute():
        raise HTTPException(status_code=400, detail="工作区挂载必须提供目标机器的绝对目录")
    mount = MountedWorkspace(validate_workspace_id(workspace_id), workspace_root, plugin_creation=payload.plugin_creation)
    try:
        await run_cleanup_shielded(lambda: lifecycle.mount_workspace(mount))
    except WorkspaceMembershipRejected as error:
        raise HTTPException(status_code=409, detail=failure_detail(
            error, stage="workspace_mount", label="工作区未挂载",
        )) from error
    return _membership(lifecycle, payload, request_id)


@router.delete("/mounts/{workspace_id}", response_model=APIResponse[RuntimeWorkspaceMembership])
@http_operation("local", "write")
async def unmount_workspace(
    workspace_id: str, payload: RuntimeShutdownRequest, request: Request,
    request_id: str = Depends(get_request_id),
) -> APIResponse[RuntimeWorkspaceMembership]:
    _require_process(payload)
    lifecycle = _workspace_runtime(request)
    try:
        await run_cleanup_shielded(lambda: lifecycle.unmount_workspace(validate_workspace_id(workspace_id)))
    except WorkspaceMembershipRejected as error:
        raise HTTPException(status_code=409, detail=failure_detail(
            error, stage="workspace_unmount", label="工作区未卸载",
        )) from error
    return _membership(lifecycle, payload, request_id)
