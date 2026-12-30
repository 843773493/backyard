from __future__ import annotations

import asyncio
import logging
from contextlib import aclosing
from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.gateway.auth import verify_gateway_token
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes._shared import get_registry
from app.gateway.runtime.port_forwarding import PortForwardManager, port_forward_failure
from app.gateway.runtime.port_forwarding.hosts import list_hosts
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_MEDIA_TYPE,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.http_operations import http_operation
from app.schemas.gateway.port_forwarding import (
    CreatePortForwardRequest,
    PortForwardHostsDTO,
    PortForwardListDTO,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.sse import event_responses

router = APIRouter(tags=["gateway-port-forwards"], dependencies=[Depends(verify_gateway_token)])
logger = logging.getLogger(__name__)


def get_port_forward_manager(request: Request) -> PortForwardManager:
    manager = getattr(request.app.state, "port_forward_manager", None)
    if not isinstance(manager, PortForwardManager):
        raise TypeError("Gateway 端口转发管理器尚未初始化")
    return manager


def port_forward_http_error(
    error: Exception, *, stage: str = "request", permission_status_code: int = 502,
) -> HTTPException:
    logger.exception("Gateway SSH 端口转发请求失败: stage=%s", stage)
    detail = port_forward_failure(error, stage=stage)
    if isinstance(error, PermissionError):
        return HTTPException(status_code=permission_status_code, detail=detail)
    if isinstance(error, LookupError):
        return HTTPException(status_code=404, detail=detail)
    if isinstance(error, ValueError):
        return HTTPException(status_code=409, detail=detail)
    return HTTPException(status_code=502, detail=detail)


@router.get("/api/gateway/port-forwards/hosts", response_model=APIResponse[PortForwardHostsDTO])
@http_operation("gateway", "read")
async def port_forward_hosts(
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    request_id: str = Depends(get_request_id),
):
    try:
        hosts = await asyncio.to_thread(list_hosts, registry)
    except Exception as error:
        raise port_forward_http_error(error, stage="hosts") from error
    return APIResponse(data=PortForwardHostsDTO(gateway_id=registry.gateway_id, items=hosts), request_id=request_id)


@router.get("/api/gateway/port-forwards", response_model=APIResponse[PortForwardListDTO])
@http_operation("gateway", "read")
async def list_port_forwards(
    manager: Annotated[PortForwardManager, Depends(get_port_forward_manager)],
    request_id: str = Depends(get_request_id),
    inspect_services: bool = False,
):
    if inspect_services:
        manager.request_process_refresh()
    return APIResponse(data=await manager.snapshot(), request_id=request_id)


@router.get("/api/gateway/port-forwards/events", response_class=StreamingResponse, responses=event_responses(
    "端口转发状态与目标进程的完整快照",
    {"snapshot": PortForwardListDTO}, models={"PortForwardListDTO": PortForwardListDTO},
))
@http_operation("gateway", "subscribe")
async def watch_port_forwards(manager: Annotated[PortForwardManager, Depends(get_port_forward_manager)]):
    async def snapshots():
        async with aclosing(manager.observe()) as source:
            async for snapshot in source:
                yield encode_event("snapshot", snapshot)

    return StreamingResponse(stream_events_with_heartbeat(
        snapshots(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
    ), media_type=EVENT_MEDIA_TYPE, headers=EVENT_NO_CACHE_HEADERS)


@router.post("/api/gateway/port-forwards", response_model=APIResponse[PortForwardListDTO])
@http_operation("gateway", "write")
async def create_port_forward(
    payload: CreatePortForwardRequest,
    manager: Annotated[PortForwardManager, Depends(get_port_forward_manager)],
    request_id: str = Depends(get_request_id),
):
    try:
        await manager.create(payload)
    except Exception as error:
        raise port_forward_http_error(error) from error
    return APIResponse(data=await manager.snapshot(), request_id=request_id)


@router.put("/api/gateway/port-forwards/{forward_id}", response_model=APIResponse[PortForwardListDTO])
@http_operation("gateway", "write")
async def update_port_forward(
    forward_id: str, payload: CreatePortForwardRequest,
    manager: Annotated[PortForwardManager, Depends(get_port_forward_manager)],
    request_id: str = Depends(get_request_id),
):
    try:
        await manager.update(forward_id, payload)
    except Exception as error:
        raise port_forward_http_error(error) from error
    return APIResponse(data=await manager.snapshot(), request_id=request_id)


@router.post("/api/gateway/port-forwards/{forward_id}/start", response_model=APIResponse[PortForwardListDTO])
@http_operation("gateway", "write")
async def start_port_forward(
    forward_id: str,
    manager: Annotated[PortForwardManager, Depends(get_port_forward_manager)],
    request_id: str = Depends(get_request_id),
):
    try:
        await manager.set_running(forward_id, True)
    except Exception as error:
        raise port_forward_http_error(error) from error
    return APIResponse(data=await manager.snapshot(), request_id=request_id)


@router.post("/api/gateway/port-forwards/{forward_id}/stop", response_model=APIResponse[PortForwardListDTO])
@http_operation("gateway", "write")
async def stop_port_forward(
    forward_id: str,
    manager: Annotated[PortForwardManager, Depends(get_port_forward_manager)],
    request_id: str = Depends(get_request_id),
):
    try:
        await manager.set_running(forward_id, False)
    except Exception as error:
        raise port_forward_http_error(error) from error
    return APIResponse(data=await manager.snapshot(), request_id=request_id)


@router.delete("/api/gateway/port-forwards/{forward_id}", response_model=APIResponse[PortForwardListDTO])
@http_operation("gateway", "write")
async def delete_port_forward(
    forward_id: str,
    manager: Annotated[PortForwardManager, Depends(get_port_forward_manager)],
    request_id: str = Depends(get_request_id),
):
    try:
        await manager.delete(forward_id)
    except Exception as error:
        raise port_forward_http_error(error) from error
    return APIResponse(data=await manager.snapshot(), request_id=request_id)
