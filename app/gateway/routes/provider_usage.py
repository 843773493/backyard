"""历史计量按所选 Gateway 读取，内部交接仅接受当前托管 Backend。"""
from __future__ import annotations

from contextlib import ExitStack, aclosing
from typing import Annotated

import httpx
from backyard_plugin_sdk.http import get_request_id, verify_local_control_request
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.auth import (
    GatewayAuthContext,
    verify_gateway_access,
    verify_gateway_token,
)
from app.gateway.control.provider_usage import (
    UsageQuery,
    UsageReport,
    UsageSync,
    UsageSyncConflict,
)
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes._shared import get_registry
from app.gateway.server.management_routes import (
    check_management_route,
    management_gateway_route,
    remote_management_stream,
)
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_MEDIA_TYPE,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from app.protocol.http_operations import http_operation
from app.schemas.canonical_params import CanonicalGatewayId, CanonicalWorkspaceId
from app.schemas.internal_v2.common import APIResponse

router = APIRouter()


@router.post("/api/internal/provider-usage/workspaces/{workspace_id}/sync", include_in_schema=False,
             dependencies=[Depends(verify_gateway_token), Depends(verify_local_control_request)])
@http_operation("local", "write")
async def sync_usage(
    workspace_id: CanonicalWorkspaceId,
    page: UsageSync,
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    backend_generation: Annotated[str, Header(alias="X-Backyard-Backend-Generation")],
    request_id: Annotated[str, Depends(get_request_id)],
):
    try:
        registry.require_backend_writer(workspace_id, backend_generation)
    except (PermissionError, LookupError) as error:
        raise HTTPException(403, "工作区计量写入者未获授权") from error
    try:
        revision = await registry.provider_usage.receive(workspace_id, page)
    except UsageSyncConflict as error:
        raise HTTPException(409, str(error)) from error
    return APIResponse(data={"gateway_id": registry.gateway_id, "revision": revision}, request_id=request_id)


@router.get("/api/gateway/provider-usage")
@http_operation("gateway", "read")
async def query_usage(
    request: Request,
    query: Annotated[UsageQuery, Query()],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    request_id: Annotated[str, Depends(get_request_id)],
    gateway_id: Annotated[CanonicalGatewayId, Header(alias=TARGET_GATEWAY_ID_HEADER)],
) -> APIResponse[UsageReport]:
    try:
        with ExitStack() as references:
            route = await management_gateway_route(
                references,
                request,
                gateway_id=gateway_id,
                gateway_connection_id=query.gateway_connection_id,
                auth=auth,
            )
            if route is not None:
                params = query.model_dump(mode="json", exclude={"gateway_connection_id"}, exclude_none=True)
                async with route.response_budget():
                    response = await request.app.state.http_client.get(
                        route.base_url + request.url.path, params=params, headers=route.headers,
                    )
                check_management_route(request, route)
                if response.status_code in (401, 403):
                    raise HTTPException(response.status_code, "目标 Gateway 拒绝读取用量")
                response.raise_for_status()
                report = APIResponse[UsageReport].model_validate_json(response.content)
                if report.request_id != request_id or report.data is None or report.data.gateway_id != gateway_id:
                    raise HTTPException(502, "远端用量响应的目标或请求身份不符")
                return report
            registered, running = registry.usage_presence()
            data = await run_sync_shielded(registry.provider_usage.query, query, registered, running)
            return APIResponse(data=data, request_id=request_id)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except httpx.HTTPError as error:
        raise HTTPException(502, "目标 Gateway 用量读取失败，请检查所选连接") from error


@router.get("/api/gateway/provider-usage/events", response_class=StreamingResponse)
@http_operation("gateway", "subscribe")
async def usage_events(
    request: Request,
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    gateway_id: Annotated[CanonicalGatewayId, Header(alias=TARGET_GATEWAY_ID_HEADER)],
    gateway_connection_id: str | None = None,
):
    try:
        response = await remote_management_stream(request, gateway_id=gateway_id,
                                                  gateway_connection_id=gateway_connection_id, auth=auth)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    if response is not None:
        return response

    async def changes():
        ledger = registry.provider_usage
        while True:
            changed = ledger.changed
            yield encode_event("provider_usage_changed", {"gateway_id": gateway_id, "revision": ledger.revision})
            await changed.wait()

    async def events():
        async with aclosing(stream_events_with_heartbeat(
            changes(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
        )) as stream:
            async for frame in stream:
                yield frame

    return StreamingResponse(events(), media_type=EVENT_MEDIA_TYPE, headers=EVENT_NO_CACHE_HEADERS)
