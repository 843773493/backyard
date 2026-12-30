"""Gateway 工作区列表路由。"""

from __future__ import annotations

import asyncio
from functools import partial
from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import (
    APIRouter,
    Depends,
    Query,
)
from fastapi.responses import StreamingResponse

from app.core.path_utils import get_gateway_root
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.auth import verify_gateway_token
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes._shared import get_registry
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.http_operations import http_operation
from app.schemas.gateway.management_targets import (
    GatewayManagementDirectoryDTO,
    GatewayManagementTargetDTO,
)
from app.schemas.gateway.workspaces import (
    GatewayClientRecoveryDTO,
    GatewayWorkspaceListDTO,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.sse import event_responses
from configs.maintenance.workspace_identity_receipt import (
    read_completed_client_recovery,
)

router = APIRouter()


@router.get("/api/gateway/client-recovery", response_model=APIResponse[GatewayClientRecoveryDTO])
@http_operation("local", "read")
async def get_client_recovery(
    _: Annotated[str, Depends(verify_gateway_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
) -> APIResponse[GatewayClientRecoveryDTO]:
    recovery = await run_sync_shielded(partial(read_completed_client_recovery,
        gateway_root=get_gateway_root(), gateway_id=registry.gateway_id))
    return APIResponse(data=GatewayClientRecoveryDTO(gateway_id=registry.gateway_id, workspace_identity=recovery), request_id=request_id)


@router.get("/api/gateway/management/gateways", response_model=APIResponse[GatewayManagementDirectoryDTO])
@http_operation("local", "read")
async def list_management_gateways(
    _: Annotated[str, Depends(verify_gateway_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
) -> APIResponse[GatewayManagementDirectoryDTO]:
    return APIResponse(data=management_directory(registry), request_id=request_id)


def management_directory(registry: GatewayWorkspaceRegistry) -> GatewayManagementDirectoryDTO:
    """只投影登记与运行 owner 的状态，不执行网络健康检查或磁盘扫描。"""
    items = [GatewayManagementTargetDTO(gateway_id=registry.gateway_id, name="本地", connection_kind="local", status="connected", generation=0, attempt=0, actions=[])]
    items.extend(GatewayManagementTargetDTO(gateway_id=connection.remote_gateway_id, name=connection.name,
        connection_kind="remote_gateway", gateway_connection_id=connection.connection_id,
        registration_id=connection.registration_id,
        source_owner=connection.source_owner,
        remote_gateway_port=connection.remote_gateway_port, host=connection.host, port=connection.port,
        username=connection.username, ssh_config_host=connection.ssh_config_host, private_key_path=connection.private_key_path,
        configuration_revision=registry.remote_connection_revision(connection.connection_id),
        enabled=connection.enabled,
        reverse_access_status=connection.reverse_access.status if connection.reverse_access else None,
        reverse_access_revision=connection.reverse_access.revision if connection.reverse_access else None,
        **registry.connection_state(connection.connection_id).model_dump(),
        ) for connection in registry.remote_gateway_connections())
    instance_id, sequence = registry.directory_version
    return GatewayManagementDirectoryDTO(instance_id=instance_id, sequence=sequence, local_gateway_id=registry.gateway_id, items=items, revision=registry.registry_revision)


@router.get("/api/gateway/management/gateways/events", response_class=StreamingResponse, responses=event_responses(
    "入口 Gateway 连接目录；订阅时发送完整快照，成功提交后合并推送最新状态",
    {"snapshot": GatewayManagementDirectoryDTO}, models={"GatewayManagementDirectoryDTO": GatewayManagementDirectoryDTO},
))
@http_operation("local", "subscribe")
async def watch_management_gateways(
    _: Annotated[str, Depends(verify_gateway_token)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
):
    async def snapshots():
        changed = asyncio.Event()
        registry.add_directory_observer(changed.set)
        try:
            while True:
                changed.clear()
                yield encode_event("snapshot", management_directory(registry))
                await changed.wait()
        finally:
            registry.remove_directory_observer(changed.set)

    return StreamingResponse(stream_events_with_heartbeat(snapshots(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS,
        close_source_on_exit=True), media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS)


@router.get("/api/gateway/workspaces", response_model=APIResponse[GatewayWorkspaceListDTO])
@http_operation("local", "read")
async def list_workspaces(
    _: Annotated[str, Depends(verify_gateway_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    check_health: Annotated[bool, Query(description="是否探测具有已发布路由的工作区健康状态")] = False,
) -> APIResponse[GatewayWorkspaceListDTO]:
    return APIResponse(
        data=await registry.workspace_directory(check_health=check_health),
        request_id=request_id,
    )


@router.get("/api/gateway/workspaces/events", response_class=StreamingResponse, responses=event_responses(
    "入口 Gateway 工作区目录；订阅和提交后返回当前权威目录，不发起健康探测",
    {"snapshot": GatewayWorkspaceListDTO},
))
@http_operation("local", "subscribe")
async def watch_workspaces(
    _: Annotated[str, Depends(verify_gateway_token)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
):

    async def snapshots():
        changed = asyncio.Event()
        registry.add_directory_observer(changed.set)
        try:
            while True:
                changed.clear()
                data = await registry.workspace_directory(check_health=False)
                yield encode_event("snapshot", data)
                await changed.wait()
        finally:
            registry.remove_directory_observer(changed.set)

    return StreamingResponse(stream_events_with_heartbeat(snapshots(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS,
        close_source_on_exit=True), media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS)
