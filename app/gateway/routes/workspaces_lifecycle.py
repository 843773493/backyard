"""Gateway 本地目录浏览与工作区生命周期路由。"""

from __future__ import annotations

import asyncio
from functools import partial
from pathlib import Path
from traceback import format_exception
from typing import Annotated
from urllib.parse import urlencode

import httpx
from boxteam_plugin_sdk.http import get_request_id
from fastapi import (
    APIRouter,
    Body,
    Depends,
    HTTPException,
    Query,
    Request,
)

from app.core.backend_identity import validate_backend_id
from app.core.env import get_project_root
from app.core.failures import failure_detail
from app.core.logging_layout import get_runtime_log_root
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.auth import (
    GatewayAuthContext,
    verify_gateway_access,
    verify_gateway_token,
)
from app.gateway.federation import (
    request_remote_gateway_management,
)
from app.gateway.federation.policy import require_federation_capability
from app.gateway.managed_workspaces import create_direct_managed_workspace
from app.gateway.registry import (
    GatewayWorkspaceRegistry,
    WorkspaceTarget,
)
from app.gateway.remote_gateway import register_remote_gateway
from app.gateway.routes._shared import (
    _directory_listing,
    directory_failure_detail,
    get_registry,
    get_workspace_runtime_controller,
    resolve_management_directory,
    resolve_workspace_key,
)
from app.gateway.routes.workspaces_managed import _remote_gateway_credential
from app.gateway.runtime.controller import GatewayWorkspaceRuntimeController
from app.gateway.runtime.local_workspace import wait_for_workspace_health
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.gateway.ssh_connections import (
    list_ssh_connection_options,
    resolve_ssh_connection_request,
)
from app.schemas.gateway.directory import GatewayDirectoryListDTO
from app.schemas.gateway.lifecycle import (
    GatewayRuntimeGroupRequest,
    GatewayRuntimeRestartResultDTO,
    GatewayRuntimeStateResultDTO,
)
from app.schemas.gateway.ssh import AddRemoteGatewayRequest, SshConnectionOptionListDTO
from app.schemas.gateway.workspaces import (
    ActivateGatewayWorkspaceResultDTO,
    AddLocalWorkspaceRequest,
    GatewayWorkspaceListDTO,
    ReorderGatewayWorkspacesRequest,
    UpdateGatewayWorkspaceRequest,
)
from app.schemas.internal_v2.common import APIResponse

router = APIRouter()


def _workspace_name(root_path: str, fallback: str = "workspace") -> str:
    name = Path(root_path).name
    return name or fallback


@router.get(
    "/api/gateway/local-directories",
    response_model=APIResponse[GatewayDirectoryListDTO],
)
async def list_local_directories(
    request: Request,
    path: str | None = Query(
        default=None,
        description="要浏览的本机目录；为空时使用用户主目录",
    ),
    limit: int = Query(default=120, ge=1, le=500),
    gateway_connection_id: str | None = Query(default=None),
    base_path: str | None = Query(default=None, description="相对路径所基于的目标目录 URI"),
    _: str = Depends(verify_gateway_token),
    request_id: str = Depends(get_request_id),
    registry: GatewayWorkspaceRegistry = Depends(get_registry),
    filesystem_root: bool = False,
    show_hidden: bool = True,
    workspace_add: bool = False,
):
    if gateway_connection_id is not None:
        query = urlencode(
            {
                **({"path": path} if path is not None else {}),
                **({"base_path": base_path} if base_path is not None else {}),
                **({"filesystem_root": "true"} if filesystem_root else {}),
                **({"show_hidden": "false"} if not show_hidden else {}),
                **({"workspace_add": "true"} if workspace_add else {}),
                "limit": limit,
            }
        )
        try:
            remote_data = await request_remote_gateway_management(
                gateway_url=registry.remote_gateway_url(gateway_connection_id),
                credential=_remote_gateway_credential(gateway_connection_id),
                method="GET",
                path=f"/api/gateway/federation/directories?{query}",
                request_id=request_id,
            )
            listing = GatewayDirectoryListDTO.model_validate(remote_data)
        except LookupError as error:
            raise HTTPException(status_code=404, detail=directory_failure_detail(error)) from error
        except httpx.HTTPStatusError as error:
            status_code = error.response.status_code
            raise HTTPException(
                status_code=status_code if 400 <= status_code < 500 else 502,
                detail=directory_failure_detail(error),
            ) from error
        except (PermissionError, RuntimeError, httpx.HTTPError) as error:
            raise HTTPException(status_code=502, detail=directory_failure_detail(error)) from error
        return APIResponse(data=listing, request_id=request_id)

    try:
        listing = await _directory_listing(
            request, path, limit=limit, base_path=base_path,
            filesystem_root=filesystem_root, show_hidden=show_hidden, workspace_add=workspace_add,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=directory_failure_detail(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=directory_failure_detail(error)) from error
    except PermissionError as error:
        raise HTTPException(
            status_code=403,
            detail=directory_failure_detail(error),
        ) from error
    except OSError as error:
        raise HTTPException(
            status_code=400,
            detail=directory_failure_detail(error),
        ) from error
    return APIResponse(data=listing, request_id=request_id)


@router.get(
    "/api/gateway/ssh-connections",
    response_model=APIResponse[SshConnectionOptionListDTO],
)
async def list_ssh_connections(
    _: str = Depends(verify_gateway_token),
    request_id: str = Depends(get_request_id),
    registry: GatewayWorkspaceRegistry = Depends(get_registry),
):
    try:
        options = await run_sync_shielded(list_ssh_connection_options, registry)
    except (OSError, RuntimeError, ValueError) as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    return APIResponse(
        data=SshConnectionOptionListDTO(items=options, config_path=str(Path.home() / ".ssh" / "config")),
        request_id=request_id,
    )


@router.post(
    "/api/gateway/workspaces/local",
    response_model=APIResponse[GatewayWorkspaceListDTO],
)
async def add_local_workspace(
    payload: AddLocalWorkspaceRequest,
    request: Request,
    controller: Annotated[GatewayWorkspaceRuntimeController, Depends(get_workspace_runtime_controller)],
    _: str = Depends(verify_gateway_token),
    request_id: str = Depends(get_request_id),
    registry: GatewayWorkspaceRegistry = Depends(get_registry),
):
    try:
        workspace_root = resolve_management_directory(request, payload.root_path)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=failure_detail(error, stage="workspace_create", label="工作区创建失败")) from error
    if not workspace_root.is_dir():
        raise HTTPException(
            status_code=400,
            detail="所选本机工作区目录不存在或不是目录",
        )

    try:
        if payload.backend_url is None:
            await create_direct_managed_workspace(
                registry=registry,
                controller=controller,
                project_root=get_project_root(),
                root_path=str(workspace_root),
                name=payload.name,
                create_directory=False,
                request_id=request_id,
                config=request.app.state.gateway_config_reload,
                plugins=request.app.state.service_plugins,
            )
        else:
            backend_url = payload.backend_url.rstrip("/")
            gateway_config = request.app.state.gateway_config
            backend_workspace_id = await asyncio.to_thread(
                registry.resolve_local_workspace_identity,
                get_project_root(),
                workspace_root,
            )
            health = await wait_for_workspace_health(
                f"{backend_url}/api/v1/health",
                backend_workspace_id,
                request_timeout_seconds=(
                    gateway_config.gateway_process_health_request_timeout_seconds
                ),
                poll_interval_seconds=(
                    gateway_config.gateway_process_health_poll_interval_seconds
                ),
            )
            registry.upsert(
                WorkspaceTarget(
                    gateway_id=registry.gateway_id,
                    workspace_id=backend_workspace_id,
                    name=payload.name or _workspace_name(str(workspace_root)),
                    name_customized=bool(payload.name),
                    root_path=str(workspace_root),
                    backend_url=backend_url,
                    connection_kind="local",
                    owner="manual",
                    managed=False,
                    backend_id=validate_backend_id(health.get("backend_id")),
                ),
                runtime=WorkspaceRuntime(
                    service_urls={"workspace_api": backend_url},
                    workspace_id=backend_workspace_id,
                ),
                activate=False,
            )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=failure_detail(error, stage="workspace_create", label="工作区创建失败")) from error
    except (OSError, RuntimeError, httpx.HTTPError) as error:
        raise HTTPException(status_code=500, detail=failure_detail(error, stage="workspace_create", label="工作区挂载失败")) from error
    return APIResponse(
        data=GatewayWorkspaceListDTO(
            active_workspace=registry.active_workspace_dto,
            items=await registry.list_dtos(check_health=False),
        ),
        request_id=request_id,
    )


@router.post(
    "/api/gateway/remote-gateways",
    response_model=APIResponse[GatewayWorkspaceListDTO],
)
async def add_remote_gateway(
    payload: AddRemoteGatewayRequest,
    request: Request,
    _: str = Depends(verify_gateway_token),
    request_id: str = Depends(get_request_id),
    registry: GatewayWorkspaceRegistry = Depends(get_registry),
):
    try:
        connection = await run_sync_shielded(resolve_ssh_connection_request, payload, registry, request.app.state.gateway_config.workspaces)
    except (LookupError, RuntimeError, ValueError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    try:
        gateway_config = request.app.state.gateway_config
        await register_remote_gateway(
            registry=registry,
            log_dir=get_runtime_log_root(),
            name=payload.name,
            host=connection.host,
            port=connection.port,
            username=connection.username,
            private_key_path=connection.private_key_path,
            ssh_config_host=connection.ssh_config_host,
            remote_gateway_port=connection.remote_gateway_port,
            remote_pair_command=connection.remote_pair_command,
            activate=False,
            health_request_timeout_seconds=(
                gateway_config.gateway_process_health_request_timeout_seconds
            ),
            health_poll_interval_seconds=(
                gateway_config.gateway_process_health_poll_interval_seconds
            ),
        )
    except (FileNotFoundError, ValueError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return APIResponse(
        data=GatewayWorkspaceListDTO(
            active_workspace=registry.active_workspace_dto,
            items=await registry.list_dtos(),
        ),
        request_id=request_id,
    )


@router.post("/api/gateway/workspaces/ssh")
async def reject_legacy_ssh_workspace(
    _: str = Depends(verify_gateway_token),
):
    raise HTTPException(
        status_code=410,
        detail=(
            "SSH 直连 Workspace API 已移除。请调用 /api/gateway/remote-gateways，"
            "只连接远端 Gateway；remote_workspace_path 与 remote_backend_* "
            "字段不再接受。"
        ),
    )


@router.post(
    "/api/gateway/workspaces/{workspace_id}/activate",
    response_model=APIResponse[ActivateGatewayWorkspaceResultDTO],
)
async def activate_workspace(
    workspace_id: str,
    request: Request,
    _: str = Depends(verify_gateway_token),
    request_id: str = Depends(get_request_id),
    registry: GatewayWorkspaceRegistry = Depends(get_registry),
):
    workspace_key = resolve_workspace_key(request, workspace_id, registry)
    try:
        registry.activate(workspace_key)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return APIResponse(
        data=ActivateGatewayWorkspaceResultDTO(active_workspace=registry.active_workspace_dto),
        request_id=request_id,
    )


@router.put(
    "/api/gateway/workspaces/{workspace_id}/default",
    response_model=APIResponse[GatewayWorkspaceListDTO],
)
async def set_default_workspace(
    workspace_id: str,
    request: Request,
    expected_default_workspace_id: Annotated[str, Body(embed=True)],
    _: Annotated[str, Depends(verify_gateway_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
) -> APIResponse[GatewayWorkspaceListDTO]:
    gateway_id, workspace_id = resolve_workspace_key(request, workspace_id, registry)
    if gateway_id != registry.gateway_id:
        raise HTTPException(status_code=403, detail="只可设置当前原生 Gateway 的默认工作区")
    try:
        await registry.set_default_workspace(workspace_id, expected_default_workspace_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return APIResponse(
        data=GatewayWorkspaceListDTO(
            items=await registry.list_dtos(check_health=False),
            active_workspace=registry.active_workspace_dto,
        ),
        request_id=request_id,
    )


@router.post(
    "/api/gateway/workspaces/{workspace_id}/reconnect",
    response_model=APIResponse[GatewayWorkspaceListDTO],
)
async def reconnect_workspace(
    workspace_id: str,
    request: Request,
    _: str = Depends(verify_gateway_token),
    request_id: str = Depends(get_request_id),
    registry: GatewayWorkspaceRegistry = Depends(get_registry),
    controller: GatewayWorkspaceRuntimeController = Depends(
        get_workspace_runtime_controller
    ),
):
    workspace_key = resolve_workspace_key(request, workspace_id, registry)
    target_before = registry.resolve(workspace_key)
    connection_id = registry.remote_connection_for_target(target_before).connection_id if target_before.connection_kind == "remote_gateway" else None
    previous_commit = registry._last_committed_snapshot
    previous_revision = registry.registry_revision
    previous_runtime = (
        registry._remote_gateway_runtimes.get(connection_id)
        if connection_id is not None
        else None
    )
    try:
        await controller.reconnect_ssh(workspace_key)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=failure_detail(
            error, stage="workspace_reconnect", label="工作区重连失败",
        )) from error
    except (PermissionError, ValueError) as error:
        raise HTTPException(status_code=409, detail=failure_detail(
            error, stage="workspace_reconnect", label="工作区重连失败",
        )) from error
    except (FileNotFoundError, OSError, RuntimeError, httpx.HTTPError) as error:
        detail = failure_detail(error, stage="workspace_reconnect", label="工作区重连失败")
        target = registry.resolve(workspace_key)
        current_runtime = (
            registry._remote_gateway_runtimes.get(connection_id)
            if connection_id is not None
            else None
        )
        published = (
            connection_id is not None
            and connection_id in target.remote_gateway_connection_ids
            and registry._last_committed_snapshot is not previous_commit
            and (
                registry._state_store is None
                or registry.registry_revision > previous_revision
            )
            and current_runtime is not None
            and current_runtime is not previous_runtime
            and registry.remote_gateway_url(connection_id)
            == current_runtime.service_urls["workspace_api"]
            and target.backend_url
            == current_runtime.service_urls["workspace_api"]
        )
        if (
            not published
            and (target.connection_kind != "local" or not target.managed)
        ):
            try:
                registry.mark_connection_error(workspace_key, detail)
            # 同步 registry 写入普通失败附加原错，进程级异常继续直传。
            except Exception as secondary_error:  # noqa: BLE001
                error.add_note("记录 connection_error 失败:\n" + "".join(format_exception(secondary_error)))
                detail += "; " + failure_detail(
                    secondary_error, stage="workspace_reconnect_record", label="记录连接失败状态失败",
                )
        raise HTTPException(status_code=502, detail=detail) from error
    return APIResponse(
        data=GatewayWorkspaceListDTO(
            active_workspace=registry.active_workspace_dto,
            items=await registry.list_dtos(),
        ),
        request_id=request_id,
    )


@router.post(
    "/api/gateway/workspaces/{workspace_id}/runtime/start",
    response_model=APIResponse[GatewayRuntimeStateResultDTO],
)
async def start_managed_workspace_backend(
    workspace_id: str,
    request: Request,
    payload: Annotated[GatewayRuntimeGroupRequest | None, Body()] = None,
    auth: GatewayAuthContext = Depends(verify_gateway_access),
    request_id: str = Depends(get_request_id),
    registry: GatewayWorkspaceRegistry = Depends(get_registry),
    controller: GatewayWorkspaceRuntimeController = Depends(
        get_workspace_runtime_controller
    ),
):
    workspace_key = resolve_workspace_key(request, workspace_id, registry)
    try:
        if (
            auth.kind == "federation"
            and registry.resolve(workspace_key).connection_kind != "local"
        ):
            raise ValueError("bounded federation 禁止委托嵌套远程工作区启动")
        result = await controller.start_managed_backend(
            workspace_key,
            request_id=request_id,
            group_request=payload,
            gateway_connection_id=request.headers.get("X-BoxTeam-Gateway-Connection-Id"),
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=failure_detail(error, stage="workspace_start", label="工作区启动失败")) from error
    except PermissionError as error:
        detail = failure_detail(error, stage="workspace_start", label="工作区启动失败")
        target = registry.resolve(workspace_key)
        if target.connection_kind != "local" or not target.managed:
            registry.mark_connection_error(workspace_key, detail)
        raise HTTPException(status_code=409, detail=detail) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=failure_detail(error, stage="workspace_start", label="工作区启动失败")) from error
    except (FileNotFoundError, OSError, RuntimeError, httpx.HTTPError) as error:
        detail = failure_detail(error, stage="workspace_start", label="工作区启动失败")
        target = registry.resolve(workspace_key)
        if target.connection_kind != "local" or not target.managed:
            registry.mark_connection_error(workspace_key, detail)
        raise HTTPException(status_code=502, detail=detail) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/api/gateway/workspaces/{workspace_id}/runtime/stop",
    response_model=APIResponse[GatewayRuntimeStateResultDTO],
)
async def stop_managed_workspace_backend(
    workspace_id: str,
    request: Request,
    payload: Annotated[GatewayRuntimeGroupRequest | None, Body()] = None,
    auth: GatewayAuthContext = Depends(verify_gateway_access),
    request_id: str = Depends(get_request_id),
    registry: GatewayWorkspaceRegistry = Depends(get_registry),
    controller: GatewayWorkspaceRuntimeController = Depends(
        get_workspace_runtime_controller
    ),
):
    workspace_key = resolve_workspace_key(request, workspace_id, registry)
    try:
        if (
            auth.kind == "federation"
            and registry.resolve(workspace_key).connection_kind != "local"
        ):
            raise ValueError("bounded federation 禁止委托嵌套远程工作区关闭")
        result = await controller.stop_managed_backend(
            workspace_key,
            request_id=request_id,
            group_request=payload,
            gateway_connection_id=request.headers.get("X-BoxTeam-Gateway-Connection-Id"),
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=failure_detail(error, stage="workspace_stop", label="工作区关闭失败")) from error
    except (PermissionError, ValueError) as error:
        raise HTTPException(status_code=409, detail=failure_detail(error, stage="workspace_stop", label="工作区关闭失败")) from error
    except (OSError, RuntimeError, httpx.HTTPError) as error:
        raise HTTPException(status_code=502, detail=failure_detail(error, stage="workspace_stop", label="工作区关闭失败")) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/api/gateway/workspaces/{workspace_id}/runtime/restart-safe",
    response_model=APIResponse[GatewayRuntimeRestartResultDTO],
)
async def safe_restart_managed_workspace_backend(
    workspace_id: str,
    request: Request,
    payload: Annotated[GatewayRuntimeGroupRequest | None, Body()] = None,
    auth: GatewayAuthContext = Depends(verify_gateway_access),
    request_id: str = Depends(get_request_id),
    registry: GatewayWorkspaceRegistry = Depends(get_registry),
    controller: GatewayWorkspaceRuntimeController = Depends(
        get_workspace_runtime_controller
    ),
):
    require_federation_capability(request, auth, "managed_workspace_admin")
    workspace_key = resolve_workspace_key(request, workspace_id, registry)
    try:
        if (
            auth.kind == "federation"
            and registry.resolve(workspace_key).connection_kind != "local"
        ):
            raise ValueError("bounded federation 禁止委托嵌套远程工作区重启")
        result = await controller.safe_restart_managed_backend(
            workspace_key,
            request_id=request_id,
            group_request=payload,
            gateway_connection_id=request.headers.get("X-BoxTeam-Gateway-Connection-Id"),
            authorize_configuration_write=partial(
                require_federation_capability, request, auth, "configuration_write",
            ),
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=failure_detail(error, stage="workspace_restart_safe", label="工作区安全重启失败")) from error
    except (PermissionError, ValueError) as error:
        raise HTTPException(status_code=409, detail=failure_detail(error, stage="workspace_restart_safe", label="工作区安全重启失败")) from error
    except (FileNotFoundError, OSError, RuntimeError, httpx.HTTPError) as error:
        detail = failure_detail(error, stage="workspace_restart_safe", label="工作区安全重启失败")
        target = registry.resolve(workspace_key)
        if target.connection_kind != "local" or not target.managed:
            registry.mark_connection_error(workspace_key, detail)
        raise HTTPException(status_code=502, detail=detail) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/api/gateway/workspaces/{workspace_id}/runtime/restart-force",
    response_model=APIResponse[GatewayRuntimeRestartResultDTO],
)
async def force_restart_managed_workspace_backend(
    workspace_id: str,
    request: Request,
    payload: Annotated[GatewayRuntimeGroupRequest | None, Body()] = None,
    auth: GatewayAuthContext = Depends(verify_gateway_access),
    request_id: str = Depends(get_request_id),
    registry: GatewayWorkspaceRegistry = Depends(get_registry),
    controller: GatewayWorkspaceRuntimeController = Depends(
        get_workspace_runtime_controller
    ),
):
    require_federation_capability(request, auth, "managed_workspace_admin")
    workspace_key = resolve_workspace_key(request, workspace_id, registry)
    try:
        if (
            auth.kind == "federation"
            and registry.resolve(workspace_key).connection_kind != "local"
        ):
            raise ValueError("bounded federation 禁止委托嵌套远程工作区重启")
        result = await controller.force_restart_managed_backend(
            workspace_key,
            request_id=request_id,
            group_request=payload,
            gateway_connection_id=request.headers.get("X-BoxTeam-Gateway-Connection-Id"),
            authorize_configuration_write=partial(
                require_federation_capability, request, auth, "configuration_write",
            ),
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=failure_detail(error, stage="workspace_restart_force", label="工作区强制重启失败")) from error
    except (PermissionError, ValueError) as error:
        raise HTTPException(status_code=409, detail=failure_detail(error, stage="workspace_restart_force", label="工作区强制重启失败")) from error
    except (FileNotFoundError, OSError, RuntimeError, httpx.HTTPError) as error:
        detail = failure_detail(error, stage="workspace_restart_force", label="工作区强制重启失败")
        target = registry.resolve(workspace_key)
        if target.connection_kind != "local" or not target.managed:
            registry.mark_connection_error(workspace_key, detail)
        raise HTTPException(status_code=502, detail=detail) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/api/gateway/workspaces/{workspace_id}/probe",
    response_model=APIResponse[GatewayWorkspaceListDTO],
)
async def probe_external_workspace_backend(
    workspace_id: str,
    request: Request,
    auth: GatewayAuthContext = Depends(verify_gateway_access),
    request_id: str = Depends(get_request_id),
    registry: GatewayWorkspaceRegistry = Depends(get_registry),
    controller: GatewayWorkspaceRuntimeController = Depends(
        get_workspace_runtime_controller
    ),
):
    workspace_key = resolve_workspace_key(request, workspace_id, registry)
    try:
        if (
            auth.kind == "federation"
            and registry.resolve(workspace_key).connection_kind != "local"
        ):
            raise ValueError("bounded federation 禁止探测嵌套远程工作区")
        await controller.probe_external_backend(workspace_key)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=failure_detail(error, stage="workspace_probe", label="工作区探测失败")) from error
    except (PermissionError, ValueError) as error:
        raise HTTPException(status_code=409, detail=failure_detail(error, stage="workspace_probe", label="工作区探测失败")) from error
    except (OSError, RuntimeError) as error:
        detail = failure_detail(error, stage="workspace_probe", label="工作区探测失败")
        target = registry.resolve(workspace_key)
        if target.connection_kind != "local" or not target.managed:
            registry.mark_connection_error(workspace_key, detail)
        raise HTTPException(status_code=502, detail=detail) from error
    return APIResponse(
        data=GatewayWorkspaceListDTO(
            active_workspace=registry.active_workspace_dto,
            items=await registry.list_dtos(),
        ),
        request_id=request_id,
    )


@router.put(
    "/api/gateway/workspaces/order",
    response_model=APIResponse[GatewayWorkspaceListDTO],
)
async def reorder_workspaces(
    payload: ReorderGatewayWorkspacesRequest,
    _: str = Depends(verify_gateway_token),
    request_id: str = Depends(get_request_id),
    registry: GatewayWorkspaceRegistry = Depends(get_registry),
):
    try:
        registry.reorder([(owner.gateway_id, owner.workspace_id) for owner in payload.workspaces])
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return APIResponse(
        data=GatewayWorkspaceListDTO(
            active_workspace=registry.active_workspace_dto,
            items=await registry.list_dtos(),
        ),
        request_id=request_id,
    )


@router.patch(
    "/api/gateway/workspaces/{workspace_id}",
    response_model=APIResponse[GatewayWorkspaceListDTO],
)
async def update_workspace(
    workspace_id: str,
    request: Request,
    payload: UpdateGatewayWorkspaceRequest,
    _: str = Depends(verify_gateway_token),
    request_id: str = Depends(get_request_id),
    registry: GatewayWorkspaceRegistry = Depends(get_registry),
):
    workspace_key = resolve_workspace_key(request, workspace_id, registry)
    try:
        update_fields: dict[str, object] = {}
        if "name" in payload.model_fields_set:
            update_fields["name"] = payload.name
        if "parent_workspace" in payload.model_fields_set:
            update_fields["parent_workspace"] = (payload.parent_workspace.gateway_id, payload.parent_workspace.workspace_id) if payload.parent_workspace is not None else None
        registry.update(workspace_key, **update_fields)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return APIResponse(
        data=GatewayWorkspaceListDTO(
            active_workspace=registry.active_workspace_dto,
            items=await registry.list_dtos(),
        ),
        request_id=request_id,
    )


@router.delete(
    "/api/gateway/workspaces/{workspace_id}",
    response_model=APIResponse[GatewayWorkspaceListDTO],
)
async def remove_workspace(
    workspace_id: str,
    request: Request,
    payload: Annotated[GatewayRuntimeGroupRequest | None, Body()] = None,
    force: bool = False,
    _: str = Depends(verify_gateway_token),
    request_id: str = Depends(get_request_id),
    registry: GatewayWorkspaceRegistry = Depends(get_registry),
    controller: Annotated[GatewayWorkspaceRuntimeController, Depends(get_workspace_runtime_controller)] = None,
):
    workspace_key = resolve_workspace_key(request, workspace_id, registry)
    try:
        target = registry.validate_target_removal(workspace_key, owner="manual_crud")
        managed_local = target.connection_kind == "local" and target.managed
        if managed_local:
            result = await controller.remove_managed_workspace(
                workspace_key, request_id=request_id, group_request=payload, force=force,
            )
            if result.status == "blocked":
                raise HTTPException(status_code=409, detail=result.model_dump(mode="json"))
        if not managed_local:
            registry.remove(workspace_key, owner="manual_crud")
            if target.connection_kind == "local":
                await controller.reconcile_registry_dependents()
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=failure_detail(error, stage="workspace_remove", label="工作区删除失败")) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail=failure_detail(error, stage="workspace_remove", label="工作区删除失败")) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=failure_detail(error, stage="workspace_remove", label="工作区删除失败")) from error
    except (OSError, RuntimeError, httpx.HTTPError) as error:
        raise HTTPException(status_code=502, detail=failure_detail(error, stage="workspace_remove", label="工作区删除失败")) from error
    return APIResponse(
        data=GatewayWorkspaceListDTO(
            active_workspace=registry.active_workspace_dto,
            items=await registry.list_dtos(),
        ),
        request_id=request_id,
    )
