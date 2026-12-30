"""入口 Gateway 的远程连接编辑与无配对测试。"""
from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Annotated

import httpx
from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Request

from app.core.failures import failure_detail
from app.core.logging_layout import get_runtime_log_root
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.auth import verify_gateway_token
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.remote_connection_test import test_remote_connection
from app.gateway.remote_gateway import update_remote_gateway_connection
from app.gateway.routes._shared import get_registry
from app.gateway.routes.workspaces import management_directory
from app.gateway.runtime.port_forwarding import PortForwardManager
from app.gateway.server.port_forwarding import get_port_forward_manager
from app.gateway.ssh_config import resolve_user_ssh_host
from app.protocol.http_operations import http_operation
from app.schemas.gateway.management_targets import (
    GatewayManagementDirectoryDTO,
    UpdateReverseGatewayAccessRequest,
)
from app.schemas.gateway.ssh import (
    RemoteGatewayTestRequest,
    RemoteGatewayTestResultDTO,
    SshConnectionOptionDTO,
    UpdateRemoteGatewayRequest,
)
from app.schemas.internal_v2.common import APIResponse

router = APIRouter()

@router.get("/api/gateway/ssh-connections/resolve", response_model=APIResponse[SshConnectionOptionDTO])
@http_operation("gateway", "read")
async def resolve_ssh_alias(
    host: str, _: Annotated[str, Depends(verify_gateway_token)], request_id: Annotated[str, Depends(get_request_id)],
):
    try:
        resolved = await run_sync_shielded(resolve_user_ssh_host, host)
    except (OSError, RuntimeError, ValueError) as error:
        raise HTTPException(400, str(error)) from error
    return APIResponse(data=SshConnectionOptionDTO(connection_id=f"ssh-config:{resolved.alias}", source="ssh_config", label=resolved.alias,
        ssh_config_host=resolved.alias, host=resolved.hostname, port=resolved.port, username=resolved.username), request_id=request_id)


@router.post("/api/gateway/remote-gateways/test", response_model=APIResponse[RemoteGatewayTestResultDTO])
@http_operation("local", "write")
async def test_gateway_connection(
    payload: RemoteGatewayTestRequest, request: Request,
    _: Annotated[str, Depends(verify_gateway_token)], request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
):
    operation = asyncio.create_task(test_remote_connection(payload, registry, get_runtime_log_root(), request.app.state.gateway_config.workspaces))

    async def cancel_on_disconnect():
        while (await request.receive())["type"] != "http.disconnect":
            pass
        operation.cancel()

    disconnected = asyncio.create_task(cancel_on_disconnect())
    try:
        return APIResponse(data=await operation, request_id=request_id)
    finally:
        disconnected.cancel()
        with suppress(asyncio.CancelledError):
            await disconnected


@router.patch("/api/gateway/remote-gateways/{connection_id}", response_model=APIResponse[GatewayManagementDirectoryDTO])
@http_operation("local", "write")
async def update_gateway_connection(
    connection_id: str, payload: UpdateRemoteGatewayRequest, request: Request,
    _: Annotated[str, Depends(verify_gateway_token)], request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    port_forwards: Annotated[PortForwardManager, Depends(get_port_forward_manager)],
):
    try:
        await update_remote_gateway_connection(registry=registry, connection_id=connection_id, payload=payload,
            config=request.app.state.gateway_config, port_forwards=port_forwards, log_dir=get_runtime_log_root())
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except (ValueError, PermissionError) as error:
        raise HTTPException(409, str(error)) from error
    except (OSError, RuntimeError, httpx.HTTPError) as error:
        raise HTTPException(502, detail=failure_detail(error, stage="connection_update", label="连接保存失败")) from error
    return APIResponse(data=management_directory(registry), request_id=request_id)


@router.put("/api/gateway/remote-gateways/{connection_id}/reverse-access", response_model=APIResponse[GatewayManagementDirectoryDTO])
@http_operation("local", "write")
async def update_reverse_gateway_access(
    connection_id: str, payload: UpdateReverseGatewayAccessRequest,
    _: Annotated[str, Depends(verify_gateway_token)], request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
) -> APIResponse[GatewayManagementDirectoryDTO]:
    try:
        registry.decide_reverse_access(connection_id, payload.expected_revision, payload.allowed)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    return APIResponse(data=management_directory(registry), request_id=request_id)


